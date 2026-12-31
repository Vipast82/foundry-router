# Installing a Studio slot (Proxmox): one code, one command

> **Do not enrol a Windows slot yet (v0.181.351).** An audit found that the lanes account could read
> the slot key and so report another administrator as the lanes account: lane work would then run
> elevated. v0.181.351 carries the fixes (the coordinator checks the lanes account itself, and the
> lanes account no longer reads anything that speaks for the slot: see "Hardening (v0.181.351)"
> below). Wait until that release has been reviewed and this note is lifted. A Linux slot is not
> affected.

Since v0.160.0. A **Studio slot** is a container that runs Roblox Studio, Rojo and Foundry's gate
runner on another machine, so track sprints are gated there instead of on your PC. You add a slot
in the router, run one installer, and sign Studio in once. Nothing else is edited by hand.

## How Foundry reaches slots (automatic since v0.162.0)

Foundry drives slots over ssh from the PC that runs the coordinator, your **main PC**. Nothing
needs pasting.

- **The main PC registers itself.** When its coordinator starts (and every 10 minutes), it:
  - makes Foundry's own key, `~/.foundry-coordinator/ssh/id_ed25519`, if there is none;
  - sends the PUBLIC half to the router. Access → Machines → **Workstations** lists it.

  A new main PC only has to start its coordinator.
- **Slots allow every registered PC.** The slot installer, then a timer on the slot host
  (`foundry-slot-keys.timer`, every 5 minutes), writes the registered keys into a Foundry block
  of `/home/studio/.ssh/authorized_keys`. **Remove** on Workstations takes a PC out within 5
  minutes. Keys you add by hand outside that block stay.
- **Slots report their ssh host key.** The coordinator gets it back and checks each slot strictly
  against Foundry's own known_hosts (`~/.foundry-coordinator/ssh/known_hosts`). A reinstalled slot
  or a reused IP updates by itself; anything else is refused.
  - A slot installed before v0.162.0 keeps trusting on first use until it is reinstalled.
  - Machines shows it as "host key not reported".
- **Check it:** `python -m foundry_client status` has a "Slot ssh" line, and Machines shows each
  PC's key and each slot's host key fingerprint.
- **Extra keys (optional):** Access → Machines → Extra ssh keys, e.g. your own key for manual
  checks.

### A user's own key (v0.181.375, off by default)

A workstation of a user who is not an admin never gets a key that every slot trusts. With
**Access → Machines → Users' own slot keys** on, it gives its own key, and a slot's host allows
that key only while the slot serves a project of that user.

- **What the key can do.** On the host it starts one program, `slot-access.py`, which runs
  Foundry's slot commands for that slot: a checkout, a gate, a reseed to another project of the
  user, the doctor, a git push into the user's own game copies, and any command inside the slot's
  own container, as its normal user (that is how a gate and the Studio tools run). No login on the
  host, no forwarding, no other container, no image update, no lanes. Everything else is refused,
  and the refusal says so. The container's name and user come from a file only the host's root
  writes. A container that has more of its host than the compose files give it (another folder or
  device, the host's network or processes, privileged mode, an added right) is refused too.
- **Each use is in the host's journal** with the workstation's name and which kind of command, never
  the script: `journalctl -t foundry-slot-access`. When the journal cannot be written, nothing runs.
- **Turn it on:** a slot host enrolled before v0.181.375 must be enrolled once more: Access →
  Machines → **New code**, then `setup-host.sh` with that code. The host then has the program and
  a credential of its own, which the container cannot read. A host without them gives no user a
  key, and Machines says "the host needs a new code".
- **When it goes.** The key is removed when the slot goes to another user, the workstation is
  revoked or removed, the user is switched off, or the switch is turned off. The host does that at
  its next refresh (up to 5 minutes): it ends the key's connections and starts the container again,
  which also stops a gate that any other workstation, an admin's too, has running there. When that
  workstation has no key for the slot any more, the slot is **signed out** as well: its home volume
  is removed, because a program the key left there would start again with the container. Sign in to
  Roblox again on the slot's desktop. (A workstation that only got a new key keeps the sign-in.)
  Then the host reports it. While a gate's marker is there, the sign-out and the report wait, for an
  hour at most. The slot's Foundry checkout goes back to the release's own files with the sign-out.
- **A slot that changes users waits for that report.** Its move shows "waiting for the slot's host
  to remove …". Nothing skips the wait, a forced move neither. After 15 minutes an alert says so.
  Cancel the move. A host that is gone for good has one way out: remove the slot on Access →
  Machines, and add it again when there is a new host.
- **A slot that leaves a user needs a new code** before the next user's key works on it: its own key
  had been that user's and got a new value.
- **A slot host of the user's own** (My account → My slots): a Linux machine or a Proxmox
  container. It belongs to that user from the start and never serves anyone else. The admins'
  workstations reach it as every slot.
- Not covered: Windows slots, and slots with lanes on. A slot's move to another user still needs
  an admin's coordinator of the new project online, for the sign-out. A user's key that somebody also added to the host by hand is not limited:
  take that line out of `/home/studio/.ssh/authorized_keys`.

## Each slot

**1. Add it in the router: Access → Machines → Add a Studio slot**

| Field | What to enter |
|---|---|
| game | the project, e.g. `animaluprising` |
| slot id | e.g. `slot-2`. Tracks bind to it: `tracks start ... --slot slot-2` |
| IP | the static IP the LXC will get, e.g. `192.168.0.52` |
| its place | the slot's **own** place (a private experience, e.g. "Animal Uprising [SLOT-2]"): its Studio link, its games URL or the place id. Never your workstation's test place or another slot's place: one place can only be open in one Studio. Since v0.181.367 a gate on the slot uses this place only, and never LIVE |
| never-sync places | your LIVE places, which Rojo must never sync into |

You get an **enrollment code** (`FNDR-XXXX-XXXX-XXXX`). It works once and expires after 30 minutes;
**New code** makes another. The slot starts switched **off**, and its installer switches it on
when its container is ready, so no gate goes to a half-built slot.

**2. Run the installer** (the Add dialog shows these commands for your release)

*Easiest: the Proxmox host makes the LXC too.* In Proxmox: Datacenter → your node → **Shell**:

    curl -fsSLO https://raw.githubusercontent.com/Vipast82/foundry-router/<release>/contrib/studio-slot/proxmox/create-slot-lxc.sh
    bash create-slot-lxc.sh

From v0.181.356 on, `create-slot-lxc.sh` is in the release's `SHA256SUMS`. To check the copy you
downloaded before running it, compare `sha256sum create-slot-lxc.sh` with its line:
`curl -fsSL https://github.com/Vipast82/foundry-router/releases/download/<release>/SHA256SUMS | grep create-slot-lxc.sh`.
The script itself checks the router's release number (a release number only, before it goes
into a URL) and the `setup-host.sh` it downloads against the same `SHA256SUMS` before it makes
the container, by the rule below (`FOUNDRY_SETUP_SHA256`, `FOUNDRY_ALLOW_UNVERIFIED`). A
`setup-host.sh` beside the script is used, unchecked and with a warning, only when it is a
root-owned file (not a link) in root-owned folders no other account can write (a sticky folder
higher up is allowed); otherwise it is ignored and the release's copy is downloaded and checked.

Foundry's own code comes from GitHub. From v0.181.363 on, when the router's release source is **Both**
([INSTALL_GIT_SERVER.md](INSTALL_GIT_SERVER.md) 7c) and the slot reaches the router over https with its
fingerprint, the slot installers and `foundry-slot update` read GitHub and the LAN copy, and stop when the
two differ.

It asks the following; Enter accepts the default shown:

| Question | Default |
|---|---|
| container id | the next free one |
| name | `foundry-slot-<id>` |
| IP/prefix (the one you entered above) | `192.168.0.50/24` |
| gateway | read from the host |
| bridge | `vmbr0` |
| storage | the first one that holds containers |
| disk | 160 GB (80 GB until v0.181.300: those slots filled to 90%+ within a month) |
| memory | 16 GB |
| cores | 6 |
| Intel iGPU passthrough | no |
| router address | none: type it, e.g. `http://192.168.0.112:11435` |
| the enrollment code | typing is hidden |

The disk, memory and cores defaults are the router's recommended slot specs. The command Access → Machines shows adds `--min-cores`, `--min-ram-gb`, `--min-disk-gb`, `--rec-ram-gb`, `--host-cores` and `--host-ram-gb` when those specs (Fleet → Setup) differ from 6 cores, 16 GB, 160 GB, 20 GB recommended and 2 cores and 4 GB kept for the host (v0.181.337).

It then:
- downloads the Debian 13 template if needed;
- creates the LXC (unprivileged, Docker-ready, starts at boot);
- runs the slot installer inside it.

*Or: a machine you made yourself* (a Debian 13 LXC with `nesting=1,keyctl=1`, or a VM). As root
inside it:

    apt-get update -qq && apt-get install -y -qq curl
    curl -fsSLO https://raw.githubusercontent.com/Vipast82/foundry-router/<release>/contrib/studio-slot/proxmox/setup-host.sh
    bash setup-host.sh --router http://<router>:11435

It asks for the code (and the router address, without `--router`).

**What the installer does**, printing ✓ per step:
1. Installs Docker, git and ssh, and creates the `studio` user.
2. Trades the code for this slot's key (saved to `/srv/studio-slot/slot-key/slot-key.txt`, mode
   600, never shown) and its settings.
3. Authorizes your workstation's ssh key.
4. Downloads Foundry at the router's version and makes the mirrors Foundry pushes to. It also
   makes the image's own checkout of that release, `/srv/studio-slot/image-src` (since
   v0.181.300; the coordinator never moves it).
5. Checks the disk (a new slot needs 40 GB free, a repair 5 GB; `--min-free-gb <n>` changes it, 0
   skips it), writes `/srv/studio-slot/slot.env` (place, router, CPUs, memory, the image tag),
   installs `foundry-slot` and its switch timer, then builds `foundry/studio-slot:v<release>` and
   starts the container. This takes **20-40 min the first time**:
   `tail -f /srv/studio-slot/build.log`. The files `foundry-slot` writes there (this log, its
   locks and markers) are made the `studio` user's first, when root made them (v0.181.366).
6. Waits until the container has pulled its secrets, then switches the slot on in the router.

Before it asks for the code, the installer fetches the router's own copy of itself and runs that
one, checked first against the release's `SHA256SUMS` (a mismatch stops it before anything
changes; `FOUNDRY_SETUP_SHA256=<hex>` pins a hash by hand). Every release from v0.181.300 on
publishes `SHA256SUMS`, so for those a sum that cannot be read (network, rate limit, the half
hour after a tag before the release files are up) **stops** the installer too;
`FOUNDRY_ALLOW_UNVERIFIED=1` runs it anyway with a loud warning. From v0.181.365 on `SHA256SUMS` must
also be signed by the release key, also for Foundry's own code when the installer's hash is pinned by hand.
It is checked before the enrolment code is used, so after a stop there the same code still works. An
installer of that release or later stops at a router that runs an older one (docs/RELEASE_SIGNING.md). An
installer before it, at a router older than v0.181.300 (no `SHA256SUMS`), says so and runs on GitHub's TLS
alone. The slot installer
reads no other downloaded file (the image's tool versions come from the release's git checkout).
`FOUNDRY_REPO=<git url>` takes Foundry and the image from a fork or a local mirror, and then the
installer runs as it is, without fetching itself. It is kept in `slot.env`, so later repairs,
`foundry-slot update` and the switch timer use the same fork or mirror.

A repair installs only packages that are **missing** (`apt-get install --no-upgrade`): it never
upgrades Docker, whose restart would restart every container on the host and kill a gate.
`setup-host.sh --upgrade-docker` upgrades Docker on its own, only when every slot on the host is
idle (`foundry-slot idle`), holding each slot's lock until Docker answers again; otherwise it
stops and changes nothing.

**3. Sign Studio in once.** Open the slot's desktop from any PC on your LAN:

    http://<slot IP>:6080/

It goes straight to the Studio desktop, connected and scaled to the window. Sign in to Roblox in
the Studio window. It stays signed in across restarts and rebuilds.

## The slot's desktop (VNC)

Since v0.161.1, the desktop (noVNC) is on the LAN by default, at `http://<slot IP>:6080/`.

- **A VNC password is optional** (none by default). Without one, anyone on your LAN can use the
  Studio, which is signed in to your Roblox account. To add one:
  - on Access → Secrets, add `SLOT_VNC_PASSWORD` to the game's group (e.g. `animaluprising`),
    keeping its default file name `slot_vnc_password.txt`;
  - restart the slot's container (`docker restart studio-slot` in the slot); noVNC then asks for
    it.

  VNC uses only the first 8 characters. Access → Machines shows "password on" or "no password".
- **Require a VNC password** (v0.181.325, off by default; Access → Machines → **Settings**): the
  desktop then opens only with the password, and stays closed while none is set.
- **Change it:** Access → Machines → the slot's **Settings** button → VNC, which sets "VNC on the
  LAN" and the port. Off means only an ssh tunnel reaches it:

      ssh -L 6080:localhost:6080 studio@<slot IP>    then http://localhost:6080/

  The slot host applies a change when its installer runs again: `bash setup-host.sh` in the slot,
  pressing Enter at the code question (or `--repair`). No new code is needed: it reads the slot's
  settings again with its own key.
- **Behind Nginx Proxy Manager:** add a proxy host to `http://<slot IP>:6080`.
  - Turn **Websockets Support** on.
  - For LAN only, add an Access List that allows your LAN and denies all others.
  - The root page already opens `vnc.html?autoconnect=1&resize=scale`, so it needs no custom
    location.

The slot is ready. On the first gate, Foundry:
- accepts the slot's ssh host key;
- pushes the track's commit, with the last `slot_history_days` of history (21), and its Foundry;
- has the slot clone the game, install its toolchain and start Rojo.

## Looking after slots

| To | Do |
|---|---|
| see a slot | Access → Machines: state (waiting for its installer, not ready yet, connected), last secrets pull, events |
| change its place, never-sync places, or switch it off | Automation → Settings → Studio slots, then deploy |
| change its VNC (on the LAN, port, password required) | Access → Machines → **Settings**, then run `setup-host.sh` again in the slot (Enter at the code question; no code needed) |
| let Studio draw on the host's GPU | Proxmox → the LXC → Resources → Add → **Device Passthrough** `/dev/dri/renderD128`, mode `0666`, then restart the LXC and run `setup-host.sh` again (Enter at the code question). Machines shows "GPU in use". slot-1 on an Intel UHD 630: ~145% CPU instead of ~1300%. **Settings → Use the GPU** off = software drawing |
| limit its CPU | Access → Machines → **Settings** → CPU limit. With no GPU, Studio redraws in software on every core it gets, even when idle. The default (0) is automatic: **all cores but 2** while the GPU draws Studio (Studio needs ~1.5 cores then, and Blender on the slot gets the rest), otherwise a third of the host's cores; at least 4. It applies within 5 minutes; the renderer's threads follow at the next container start |
| a smaller desktop (less drawing) | Access → Machines → **Settings** → desktop size, e.g. `1920x1080`, then run `setup-host.sh` again (Enter at the code question). Gate screenshots get that size |
| repair, upgrade or apply changed settings | run `setup-host.sh` again in the slot and press Enter at the code question (or `--repair`): **no code needed**. It reads the slot's settings again with its own key (`GET /v1/foundry/secrets/enrollment`), keeps the key, and leaves the Foundry checkout alone while the slot runs (the coordinator moves it before each gate). Since v0.181.300 it builds the image from `image-src` at the router's release and recreates the container **only while the slot is idle**; a busy slot keeps running and switches at its next idle |
| see which image a slot runs | Fleet: "image v<release>" next to "Foundry v<release>" on the slot's row (a warning when it is older than the last release that changed the image, or has no release label). On the slot: `foundry-slot status` |
| update the image only | on the slot, `foundry-slot update` (as `studio` or root: no code, no apt), or `setup-host.sh --update`; from the workstation `python -m foundry_coordinator slot-keep <project> image --yes [--slot <id>]`. See **Updating a slot** below |
| move a slot to another project | Access → Machines → **Assign to** (v0.181.307). The old project's coordinator releases it; the new one's reseeds it (v0.181.308): `foundry-slot reseed` makes the game's mirror, sets the slot's project and recreates the container when idle (the Studio sign-in stays), then the game is pushed and checked out and `foundry-slot doctor` checks the container, the project, the mirror, Studio, the Studio MCP, the TEST place and HTTP requests. The row shows **ready for &lt;project&gt;** or the doctor's reason; the project uses the slot only once it is ready. A gate for another project is refused on the slot (`slot-checkout --expect-project`). Since v0.181.337 the coordinator also checks the slot's project before its Studio repair, the lane copy and a cancel's stop (exit 9, "SLOT-GUARD"), an mcp_push project's reseed pushes HEAD into Studio for real once every check passed, and with users on every reseed checks the slot's Roblox account (the slot upkeep also checks it hourly and after each container start). A slot installed before v0.181.308 needs `setup-host.sh --repair` (or an image update) first |
| check a slot by hand | on the slot, `foundry-slot doctor [--project <id>] [--place-id <n>]`: one ok/FAIL line per check |
| uninstall a slot from its host | `setup-host.sh --uninstall` with both choices, see **Uninstalling a slot** below |
| reinstall with a fresh key | **New code**, then run `setup-host.sh` again with it (`--reenrol` asks for one on an enrolled slot); a running slot container is restarted with the new key |
| revoke a slot (stolen, retired) | **Revoke**: its key stops working now, and the slot deletes its secret files at its next pull. A code that waits ends too. For a workstation, Revoke also ends its control-center sessions and its hold on projects, takes its ssh key off every slot host, and cancels a waiting code of its Studio slot; a Studio slot that is enrolled keeps its own key, so revoke it as well |
| remove a slot | **Delete**: removes its key and its settings; the LXC itself is untouched (`pct destroy <id>` on Proxmox) |
| check from the slot | `docker exec studio-slot slot-secrets --status`, `docker logs studio-slot` |

## A slot given to another user: the sign-in (v0.181.324, v0.181.337)

With users on, each slot's Studio is signed in to one Roblox account: the account of the user
whose project holds the slot. All admins count as one account, so a move between admins'
projects, or inside one user's projects, changes nothing.

- **Only Assign to moves a slot to another user** (admin only). The move is refused unless users
  are on, the new project has an admin's coordinator online on v0.181.324 or newer, the slot is a
  Linux slot host, and the slot has no lanes. A Windows slot moves too since v0.181.354, with
  both its accounts given fresh profiles ("A Windows slot given to another user" below). A local
  slot: sign Studio out by hand, delete the slot and add it again.
- **The sign-out.** The new project's coordinator runs `foundry-slot reseed --signout`: it removes
  the Studio sign-in volume (the old user's Roblox session; Studio installs again on start). A slot
  host whose `foundry-slot` does not say it signed out stops the reseed: run `setup-host.sh
  --repair` on the slot host.
- **The account check.** `foundry-slot doctor --account-only --roblox-user <id>` asks Studio which
  account is signed in. The id is the owner's Roblox user id (My account, or Access → Users). No
  account, another account, or no id for the owner puts the slot in **needs sign-in**: it is not
  used for tracks or gates until the sign-in is done. It is checked again every 3 minutes.
- **The Inbox.** Whoever sees the project (its owner, an admin) gets a **Sign-in** item: who signs
  in, the state, **Open the slot desktop** (only after the slot was signed out) and **Check
  again** (at most 3 a minute per slot and person, v0.181.339). The owner signs in to Roblox in
  the slot's Studio on that desktop. Access → Machines shows "sign-in pending", and hides **Use
  anyway** meanwhile.
- **Later checks (v0.181.337).** Every reseed checks the account when the slot's settings name the
  owner's Roblox user (the router writes it only while users are on). The slot upkeep also checks
  it on an idle slot every hour and after every container start. Studio or its MCP not answering
  three rounds in a row on an idle slot also counts as needs sign-in (Studio stops at its sign-in
  screen when it was signed out). Fleet shows "needs sign-in" until a reseed passes.
- A slot whose settings name no Roblox user (users off, AnimalUprising's slots) is never checked.

## Updating a slot (v0.181.300)

A slot has two things that need to follow a release:

- **Its Foundry code** (`/srv/studio-slot/foundry`, mounted read-only in the container). The
  coordinator sends the workstation's deployed Foundry before every gate. Since v0.181.300 its slot
  upkeep also sends it to an **idle** slot whose Foundry is older than the coordinator's, at most
  once an hour (events `slot_foundry_updated` / `slot_foundry_update_failed`). Never while a track
  or a lock holds the slot; the slot host also checks that no gate, Blender job or Studio MCP runs
  before its checkout moves. Nothing to do by hand. `slot-keep <project> foundry` sends it now.
- **Its image** (Studio, Wine, Vinegar, Rojo, the Studio MCP, Blender, Kilo, OpenCode, the slot
  scripts). It changes only when a release changes `contrib/studio-slot/`. Fleet warns when a slot's
  image is older than the last such release, or has no release label (every image built before
  v0.181.300). To update it:

      foundry-slot update                 # on the slot, as studio or root
      setup-host.sh --repair              # once, on a slot installed before v0.181.300 (it installs foundry-slot)

  `foundry-slot update` does not replace `foundry-slot` itself; `setup-host.sh --repair` does. Run that
  once on each slot host after the router runs v0.181.365: from then on it builds only a release that is
  signed (docs/RELEASE_SIGNING.md).

  `foundry-slot update` fetches the router's release into `/srv/studio-slot/image-src`, builds
  `foundry/studio-slot:v<release>` (only the changed layers: minutes; 20-40 min when nothing is
  cached) and labels it `org.foundry.release=<release>`. Then:
  - **idle slot**: the container is recreated on the new image (Studio restarts and stays signed
    in);
  - **busy slot**: "will switch at the next idle". `foundry-slot-switch.timer` checks every 10
    minutes and switches as soon as it is idle. `foundry-slot status` shows what waits.

  Options: `--version X.Y.Z` (default: the router's), `--no-switch`, `--switch-now` (restarts
  Studio even while busy: a gate in progress fails), `--rebuild`, `--min-free-gb <n>` (default 5),
  `--slot <id>` on a host with several slots. Exit code 3 = built, waiting for the next idle.
  The old image is kept until the new one runs; after the switch, images older than the previous
  release are removed.

**Busy** means any of:

- a live gate marker, one per gate run (`slot-busy.gate.<task>-<pid>-<n>`): the coordinator writes
  it on the slot host from before the AU push to the end of the gate, renews it every 15 minutes,
  and removes only its own when the gate ends (lanes can run several gates on one slot). One left
  by a killed coordinator runs out an hour after its last renewal;
- a live coordinator lease (`slot-busy.lease.<machine>-<project>`), renewed every 10 minutes while
  a track or a lock holds the slot. Each coordinator removes only its own lease: a second project
  on the slot, or a standby junction's coordinator, that sees the slot free never removes
  another's;
- a gate, `slot-checkout`, Blender or Studio MCP process in the container. A Kilo server whose
  Studio MCP points at the slot keeps it busy for as long as that MCP runs;
- a docker that cannot say: an error from `docker inspect` or `docker exec` counts as busy, never
  idle.

Markers and leases are cleared only by age (10 minutes after they ran out), by `foundry-slot`.
The last busy check and `docker compose up` run under the slot lock (`$ROOT/.slot.lock`, flock);
a gate writes its marker, and the idle Foundry push checks and moves the checkout, under the same
lock, so no gate can start between the check and the switch (a gate that arrives during a switch
waits for it, up to 5 minutes). One `foundry-slot update` or switch runs at a time per slot
(`$ROOT/.update.lock`): the timer waits for the next round, a second manual update is refused.

**The order for a new release:** the router first, then the workstation (deploy, then restart the
Foundry Client: Update now does both; Fleet shows the same release for its client and its
coordinator), then the slots (Foundry follows by itself; the image only when Fleet warns).

## Uninstalling a slot

    setup-host.sh --uninstall --keep-state|--delete-state --keep-game|--delete-game [--slot <id>] [--yes]

Both choices are required; it never runs without them, and it asks you to type the slot id unless
`--yes`.

| | keep | delete |
|---|---|---|
| state: `slot.env`, the slot key, the Foundry checkouts (`foundry`, `foundry.git`, `image-src`), the Studio sign-in volume (`proxmox_studio-home`, or `studio-<slot>_studio-home` for a further slot on the host), the lane store, the images | kept: `setup-host.sh --repair` reinstalls with the same key | removed |
| game: the bare game mirror `<game>.git` (the biggest part, ~36 GB) | kept | removed |

Always: the container stops and is removed, and the slot's key and switch timers go. With no other
slot left on the host, the workstations' keys block in `/home/studio/.ssh/authorized_keys` (keys you
added by hand stay), `foundry-slot-keys`, `foundry-slot` and the users' key program go too. Docker, git and the `studio` user
stay. **The router is not told**: Revoke or Delete the slot on Access → Machines.

## Lanes on a slot (Distributed Foundry, being built: phase b)

A slot can also hold **lanes**: the lane's worktree, its Kilo / OpenCode sessions and its
checks run on the slot, and the coordinator fetches the commits back
(`docs/DISTRIBUTED_FOUNDRY.md`). Everything is off until you turn on all of the following, in
this order. Only on a spare slot until the pilot (release b-4) has passed:

1. Access → Machines → the slot → **Lanes: on**. This makes the slot's two model keys
   (`<slot>-kilo`, `<slot>-opencode`) and needs the secret store unlocked.
2. Automation → Settings → Studio slots → the slot → **lanes** on.
3. Run `setup-host.sh --repair` on the slot host (or press Enter at the code question): no code
   is needed, it reads the settings again with the slot's key (a slot installed before
   v0.181.271 has no repair yet: **New code** once). With lanes on, it makes
   `/srv/foundry-lanes/<project>.git` and adds `docker-compose.lanes.yml`: the lane agent,
   Kilo and OpenCode, on the slot host's 127.0.0.1 only.
4. Automation → Settings → the project → **remote_lanes** on.
5. `tracks start <project> <name> <sprints> --slot <slot>` makes the lane on the slot.

To check:
- `tracks status` shows `on <slot> (remote)` and `lane tunnel <slot>: up`;
- on the slot host, `docker exec studio-slot tail /home/studio/lane-agent.log` (the container's
  own home; a further slot's container is `studio-<slot>`).

What a lane on a slot does (v0.181.270):
- **Runs on the slot:** its sessions (the slot's own Kilo / OpenCode), its Lune rows, its Studio
  gate and Studio MCP.
- **Here:** the coordinator reads it through a sparse read mirror, `<game>/.lanes/<slot>/<lane>`.
- **At merge time** it is brought home (`tracks bring-home` does the same by hand) and merges as a
  local track.
- **Not yet:** Blender on a lane. A Windows slot can run Studio since v0.181.345 (see "A Windows
  slot" below); do not enrol one yet (the note at the top of this page).

Turn any switch off to go back: new lanes are then made on this machine as before.
Cut-over steps: `docs/plans/DISTRIBUTED_FOUNDRY_CUTOVER.md`.

## Several slots on one host

Add a second slot with the same IP on Access → Machines. The router gives it its own layout, so
the first slot changes nothing:

| | the host's first slot | each further slot |
|---|---|---|
| folder | `/srv/studio-slot` | `/srv/studio-slot/<slot>` (`foundry_host_dir` = `.../<slot>/foundry`) |
| container | `studio-slot` | `studio-<slot>` (its own compose project and studio-home volume) |
| noVNC port | 6080 | 6080 + n |
| lane ports (agent, Kilo, OpenCode) | 47811, 4096, 4097 | 47811 + n, 4096 + 2n, 4097 + 2n |
| lane folder | `/srv/foundry-lanes` | `/srv/foundry-lanes/<slot>` |
| key timer | `foundry-slot-keys.timer` | `foundry-slot-keys-<slot>.timer` |

`setup-host.sh` reads the folder from the slot's settings. With more than one slot on the host,
`--slot <id>` picks the one to repair. Every value can still be set by hand on Automation →
Settings → Studio slots.

## Another game on a slot

A slot of a project other than AnimalUprising keeps that game's mirror as
`/srv/studio-slot/<project>.git` (the container's checkout: `~/work/<project>`). Since v0.181.300
the installer takes the mirror's name from the slot's own settings on the router (`au_push_url`,
written when the slot is added), and the project rule only for settings older than that. AnimalUprising
keeps `AnimalUprising.git`, so the current slots change nothing. The AU LIVE place stays on Rojo's
never-sync list by default (the compose file's `ROJO_NEVER_PLACE_IDS` default); another game sets
its own never-sync places on Access → Machines.

## A Windows slot (draft)

`install\slot.ps1` is the Windows twin of `setup-host.sh` (decision Db5: run it only after the
Linux lane pilot has passed; it has not run on a real slot yet).

The owner's steps, in order, from a bare PC to a pilot gate (the three accounts, the PC's
settings, the install command and a smoke checklist) are in
[WINDOWS_SLOT_RUNBOOK.md](WINDOWS_SLOT_RUNBOOK.md). This section explains what each part does.

1. Access → Machines → **Add a Studio slot**, **system: Windows**, and the **ssh user**: the Windows
   administrator account the installer runs as (the coordinator logs in as it). The router sets
   the slot's `os = windows` and `studio = native` (no container) and shows the PowerShell line.
2. As that administrator on the Windows machine:

   ```powershell
   irm https://raw.githubusercontent.com/Vipast82/foundry-router/v<release>/install/slot.ps1 -OutFile slot.ps1
   powershell -ExecutionPolicy Bypass -File slot.ps1 -Router http://<router>:11435 -StudioUser <studio account> -LanesUser <lanes account>
   ```

   An https router: `-Router https://<router>:11436 -Fingerprint <SHA-256>`, or your DNS name with a
   trusted certificate and no fingerprint. A stored fingerprint stays until you give another one or
   `-Fingerprint none` (on Linux `--fingerprint none`): [INSTALL_ROUTER.md](INSTALL_ROUTER.md), section 6.
3. It installs Git and Python 3.12 (winget, at `install\pins.env`'s versions where winget takes
   one), Node 22 from nodejs.org (the win-x64 zip at `NODE_VERSION`, into `Program Files\nodejs`,
   SHA-256 checked against `NODE_WINDOWS_SHA256` or nodejs.org's `SHASUMS256.txt`; another Node
   major version already installed stops it), Kilo and OpenCode (npm, integrity checked); the OpenSSH server with Git for
   Windows' bash as its shell; the workstation keys in `administrators_authorized_keys` and the
   scheduled task **Foundry slot keys** that keeps them in step every 5 minutes (as SYSTEM:
   `install\slot-keys-win.py`, lines it manages end in `foundry-managed`, lines you added stay);
   the game copy and the lane store under `C:\Foundry`; the Foundry Client with `[lane]` on at
   sign-in; then `doctor --platform`.
4. Run it again without a code to repair / upgrade (`-Repair`); the Kilo and OpenCode server
   passwords and your `client.toml` edits are kept. `-Reenrol` asks for a code.
5. Install Roblox Studio and sign in once yourself. Studio on a Windows lane is not built yet.

**What a Windows slot does today (v0.181.343, Windows slot parity D49, part 1).** It holds lanes.
The coordinator's commands run in Git bash on the machine itself, under `C:\Foundry` (the installer
refuses another `-Root`). The installer writes `C:\Foundry\studio-slot\slot.env`, which names the
project the slot serves; the coordinator's guard reads it. After **Assign to**, run the installer
again so it names the new project. The installer also puts `slot-proc` in `C:\Foundry\bin`, which
checks and stops processes by command line, because Git bash has no pgrep or pkill. The host lock
is a folder (`.slot.lock.d`), because Git bash has no flock; a lock folder untouched for 15 minutes
is taken over. `slot-keep foundry` works as on Linux. The busy check reads every process on the
machine: a Studio MCP server (`robloxstudio-mcp`, `studio-mcp-official`) someone runs there by hand
counts as busy, so keep the slot machine for the slot.

**The Studio MCP relay (v0.181.344, D58, D59).** On a Windows slot, Studio runs in a second,
non-admin Windows account that also holds the owner's Roblox sign-in. The admin account that ssh
logs in to is for upkeep only (D59). The coordinator's commands arrive over ssh with no desktop,
so they do not start Studio's MCP servers themselves. The Foundry Client, running in the Studio
account's session, starts them there and passes their input and output through 127.0.0.1 (the
client setting **Studio MCP relay**, `studio.mcp_relay`, off by default). At each start the
client writes the port and a fresh token to its relay file, which the gate and the sessions read:
`C:\Foundry\studio-slot\relay\mcp-relay.json`, readable only by the Studio account,
administrators and SYSTEM (the client sets that on the file). Only the Studio account and
administrators write in the folder, so no one else can replace the file. Since v0.181.351 the
Studio account writes only below it, never the folder itself (see "Hardening (v0.181.351)"). The caller names only which server
(Studio's own `mcp.bat` of the Studio account, or the pinned `robloxstudio-mcp`); the client
never runs a command it is sent. A gate on a Windows slot sets `FOUNDRY_MCP_OFFICIAL` and
`FOUNDRY_MCP_COMMUNITY` to the relay connector, and the installer puts the wrappers
`studio-mcp-official` and `robloxstudio-mcp` in `C:\Foundry\bin` for the sessions' Kilo.

**Which Studio MCP tools the relay lets through (v0.181.352, D64).** The lanes account runs both
the lanes' agents and the gate's pipeline (D60), so the relay cannot tell them apart. It lets
through one list for every session (Victor: "One list for the account"), the gate's tools and
the lanes': on the community server `execute_luau`, `solo_playtest`, `multiplayer_playtest`,
`eval_server_runtime`, `eval_client_runtime`, `get_runtime_logs`, `capture_screenshot`,
`get_connected_instances` and `get_request_status` (which Studio a call goes to, and the answer
of a long call) and `set_device_simulator` (device sizes); on the official server
`execute_luau`, `get_studio_state`, `get_console_output`, `list_roblox_studios` and
`start_stop_play` (a fresh Server VM). Each tool's reason is written beside the list in
`foundry_client/mcp_relay.py`. A call to any other tool is answered by the relay as an error and
never reaches the server; a tool list shows only these, and the server's first answer offers only
tools and names the list, so every agent's context holds fewer tool definitions. Only the
methods a tool session needs pass (initialize, ping, the tool list and calls, logging and
notifications); resource and prompt lists come back empty from the relay and anything else is
refused. The relay passes what it parsed, never the raw line, and refuses duplicate keys, NaN and
batches, so a server cannot read a message another way than the relay did. An argument that
names a file must be a plain drive path inside the slot's game copy
(`C:\Foundry\studio-slot\work\<game>`), checked as text before the disk is read; no listed tool
takes one today (and the Studio account cannot read the game copy: D61's deny). An agent's Kilo
asks for the lanes' tighter list (`--profile lane`: without the official server's `execute_luau`,
which the community server's does). **The tighter list cuts context only; it is not a security
line:** anything running as the lanes account can open a session without it.

**What the list does not stop.** `execute_luau` and the runtime evals stay on the list (the gate's
push and checks need them), and they run any Luau in the owner's signed-in Studio. That code can
change the open place (a Team Create or cloud place saves to Roblox without `save_place`), insert
assets with InsertService, make the HTTP requests a plugin may make, and, in a playtest's server,
reach the universe's DataStores, MemoryStores and MessagingService when Studio access to API
services is on. The list stops the MCP tools that do those things directly (Open Cloud, uploads,
experience and monetization settings, saving the place, HTTP, Creator Store inserts, generation),
script edits in Studio (Rojo would not keep them), rbxm import and export and recordings (they take
file paths), and simulated input.

**Accepted risk: what `execute_luau` can do (v0.181.354).** On a Windows slot, `execute_luau` and
the runtime evals are open to anything that runs as the lanes account: the gate's pipeline, and
the code the lanes' agents write and run. Luau run that way has the reach of a Studio plugin in the
owner's signed-in Studio. It can change and save the open place (a Team Create or cloud place saves
to Roblox), insert assets, make a plugin's HTTP requests, and reach the universe's DataStores,
MemoryStores and MessagingService in a playtest when Studio access to API services is on. It cannot
publish the place to players by itself, and the relay opens only the slot's own place (v0.181.354:
the reopen takes its place from the Studio account's own settings). The gate cannot work without
these tools, so this is accepted, not fixed: give a Windows slot only to a project whose owner
accepts that the AI's code acts in Studio with their Roblox sign-in, keep Studio access to API
services off in the slot's places unless a test needs it, and keep the place a TEST place
(`STUDIO_OPEN`).

**Refused calls reach the Lead.** `foundry-slot status` prints `relay-tools: limited, <n> refused
(last: <tools>)` (from the relay's ping), or `not limited` for a Studio client older than this
release. The upkeep reads it with the status it already reads. The board and the Lead's view name
the count, an event `slot_relay_refused` comes when it grows, and Fleet shows it on the slot's row
(a warning, `windows_relay_tools`, only when the relay limits nothing). A sprint on a Windows slot
is told the list, that a refusal is a tooling stop, and to report BLOCKED rather than retry.

**The Studio gate on a Windows slot (v0.181.345, D49 W2).** Make the Studio account yourself
first: a standard (not administrator) local account. Sign in to it once, install Roblox Studio
there and sign in to Roblox with the owner's account. Name the slot's TEST place so its window
title starts with `[SLOT-` (or change `studio.title_match` on that account's client page). Then
run the installer again, as the admin account, with `-StudioUser <that account>`. It refuses an
account that does not exist, is not a standard account (v0.181.351: `account-check.ps1`, below),
is the admin account itself or has never signed in. It then:

- makes `C:\Foundry\studio-slot\relay`: the Studio account may write below it (v0.181.351: on
  the folder itself only list, read, add a file and add a folder), the lanes account
  (v0.181.345: the admin account) may read, administrators and SYSTEM have full control,
  nothing is inherited;
- writes the Studio account's Foundry Client settings in its own profile: no lanes and no
  servers, its page on port 47812, the relay on and readable by the lanes account too
  (`studio.mcp_relay_reader`), and the Studio reopen for the gate (the place from the slot's
  router settings, no idle wait, at most 20 an hour). With no place set on Access → Machines yet,
  the reopen stays off: set the place, then run the installer again;
- registers the task "Foundry Studio client", which starts that client when the Studio account
  signs in (keep that account signed in: Studio needs its desktop);
- sets the lanes account's client (v0.181.345: the admin account's) up to serve the game copy
  `C:\Foundry\studio-slot\work\<game>` with Rojo on port 34872; that client starts at boot
  with no sign-in and without administrator rights (task "Foundry lanes client");
- puts `slot-checkout` and `studio-reopen` in `C:\Foundry\bin`;
- tells the router that Studio gates run here (the slot setting `studio_gate`, shown as
  **Studio gates run here** in the slot's Settings on Access → Machines), once the place is set
  and the Studio account's client has written its relay file: sign in to the Studio account
  after the first run, then run the installer again.

Every run also makes `C:\Foundry` writable only by administrators (elevated) and SYSTEM, and
owned by administrators; other accounts may read, and the lanes account writes only its folders
(below). So neither the Studio account nor the lanes account changes what SYSTEM and the
elevated admin run there. A run without `-StudioUser` after one with it undoes it: the task
"Foundry Studio client" goes (the lanes account's client stays, its Rojo set up).

Without `-StudioUser` the slot holds lanes but runs no Studio gate. With it, a track may be bound
to the Windows slot, slot fill offers it any sprint except one that needs Blender or whose needs
are unknown (Blender stays on Linux slots, outside D49; `tracks create --slot` and `set-slot`
refuse it too), and a lane on it may need Studio. The gate runs `slot-checkout` there: it
moves the game copy (checked out with `core.autocrlf` off and `core.eol` lf, as committed),
restarts the lanes
client's Rojo and reopens Studio when files are added or the project file changes, and for a game
that pushes its scripts (`studio_sync = "mcp_push"`) stops Rojo and lets the gate push. Studio is
reopened by the Studio account's client, asked through the relay: it closes Studio, ends it when
it asks to save (a slot's place comes from the game's commit), removes its auto-recovery copies,
and opens the place. A slot whose relay file is missing fails the checkout at once, naming it.
A Windows slot's checkout may take 35 minutes by default (`checkout_timeout_s` 2100: the reopen
may wait out a Studio update). The slot's Foundry python never imports from the game copy.
In v0.181.345 the gate's pipeline and the lanes ran as the admin account: v0.181.347 (D60,
below) moves them to a third, non-admin lanes account. Check in the pilot that the lanes client
started by the boot task (S4U: no stored Windows credentials) runs Kilo, OpenCode and git as it
did from the sign-in entry, and that a relay connector left by an ended ssh session ends too
(else it holds one of the client's 2 request places until its reopen ends).
Not verified on a real Windows slot yet: this is the pilot (owner steps). A Windows
machine holds one slot.

**Reseed and account checks on a Windows slot (v0.181.346, D49 W3, first half).** The installer
also puts `foundry-slot` and `slot-secrets` in `C:\Foundry\bin`, and writes the router's address
and its pinned certificate fingerprint (neither is a secret) into
`C:\Foundry\studio-slot\slot.env`. `slot-checkout` runs `slot-secrets` before each move, as a
Linux slot does: a changed place reaches the slot without running the installer again (the lanes'
keys are still copied by the installer: run it again after a lane key changes). `foundry-slot` is the Linux one's twin, run by the coordinator over ssh:

- `status`: the slot's Foundry, the project it serves, when Studio started, busy or idle.
- `idle`: busy while a gate marker or a coordinator lease is live, or a gate, `slot-checkout`,
  Blender or Studio MCP process runs on the machine (a lane's relay connector too), or the
  process list cannot be read.
- `reseed --project <id> [--game <Name>]` (Assign to between the same owner's projects): under
  the slot lock and only when idle (else exit 3, nothing changed), it makes the game mirror,
  marks the slot as moved, sets the project in `slot.env` and pulls the slot's settings again
  (it never touches the lanes account's client: the next checkout, run as that account with the
  slot marked moved, points its Rojo at `work\<Name>`). The pull must be a full answer for the new project and name a TEST place for the slot
  (`slot-secrets --verify`): a router that does not answer, a locked secret store or a project
  with no place for the slot fails the reseed. The next checkout checks the same, points Rojo at
  the game's copy, restarts it (or leaves it stopped for a game that pushes its scripts) and
  reopens Studio there; until all of that worked the slot stays
  marked as moved and the checkout fails.
- `doctor`: one ok/FAIL line per check, as on Linux, with the relay to the Studio account's
  client first (`FAIL relay: ...` is a slot problem, not a sign-in); the place, HTTP and the
  Roblox account are read through the relay (`mcp_relay luau`); `--sync mcp_push [--push]`
  checks that Rojo is stopped and pushes (dry run, or for real when everything else passed).

The coordinator reseeds a Windows slot that runs Studio gates (`studio_gate`) as it does a Linux
slot host (reseed, push, checkout, doctor), and runs the hourly account check there too, again
after every Studio start. A Windows slot installed before v0.181.346 uses the copy of
`foundry-slot` in its Foundry checkout for its status, busy check and doctor; its reseed fails
(no router address in its `slot.env`) until the installer runs again. A Windows slot without the
Studio gate stays "manual" (nothing to reseed). A Windows slot with the Studio gate and a lanes
account is signed out by Foundry when it moves to another user (v0.181.348, below);
`foundry-slot update` is refused there (a Windows slot has no image); `spec-check` runs there
since v0.181.349 (below). Its desktop is reached with Remote Desktop, signed in as the slot's
Windows account; Access → Machines shows that address in place of a noVNC link.

**The lanes account (v0.181.347, D60).** A third Windows account runs the lanes, Rojo and the
gate's checkout and pipeline (the game copy's own tools: `tools/gate.ps1`, rokit, wally, Lune),
so none of them runs as the admin account that Windows makes elevated over ssh. The admin
account is for upkeep only: `foundry-slot` (status, idle, reseed, doctor), the Foundry push, the
slot lock and the gate markers. Make the account yourself: a standard local account, not an
administrator and not the Studio account, and sign in to it once. (v0.181.353, D62: you no
longer install Rokit in it. The installer puts a pinned `rokit.exe` in `C:\Foundry\tools`, and
the account's Rokit home is `C:\Foundry\studio-slot\rokit`, outside its profile; the installer
sets that account's own `ROKIT_ROOT` and user Path to it. The gate's checkout runs `rokit
install` (on a game copy's first checkout, and whenever the Rokit home has no tools yet) and
`wally install` as that account there.) Then run the installer as the admin account with
`-LanesUser <that account>` (with `-StudioUser` too for a slot that runs Studio gates). The
installer requires it; a later run without it takes the account named before (from
`slot.json`). It refuses an account that does not exist, is not a standard account
(v0.181.351: `account-check.ps1`, below), is the admin account or the Studio account, or has
never signed in. It needs Git 2.46 or newer (`winget
upgrade --id Git.Git`). It then:

- allows the workstation keys for that account in `C:\ProgramData\ssh\foundry_lanes_keys`
  (administrators and SYSTEM only, as `administrators_authorized_keys`), and names that file for
  that account alone in `sshd_config` (a `Match User` block between `# foundry-lanes begin` and
  `# foundry-lanes end`; checked with `sshd -t`, and put back as it was on a refusal). sshd never
  reads that account's own `~\.ssh\authorized_keys`, so a lane's agent cannot add a key. The task
  **Foundry slot keys** keeps the file in step with `administrators_authorized_keys`;
- lets that account write only below `C:\Foundry\lanes` (the lane stores and worktrees),
  `C:\Foundry\studio-slot\work` (the game copies) and `C:\Foundry\studio-slot\state` (the
  checkout's marks, moved there from the slot folder), never those folders themselves
  (v0.181.351). In `C:\Foundry\secrets` it reads, adds, replaces and removes files (a replace
  needs that) but makes no folder. It reads its own lanes key (v0.181.351: never the slot key) and
  the Studio account's relay file (`studio.mcp_relay_reader` is set to its SID, on a slot set up
  before too; the Studio account's client starts again when it is signed in, else sign it out
  and in: Studio gates stay off until the relay file names the lanes account). Its
  `~\.gitconfig` trusts `C:/Foundry/*` (`safe.directory`, written by that account itself),
  because administrators own those folders. The installer refuses a link (junction or symbolic link) anywhere under the folders
  that account writes, and its recursive `icacls` calls never follow one (`/L`), so it never
  changes another account's files through one;
- installs Kilo and OpenCode in `C:\Foundry\npm` (every account reads it; npm's own global
  folder is in the admin's profile) and points that account's client at them;
- has that account write its own Foundry Client settings in its profile (a one-shot task run as
  it: this elevated installer never reads or writes that account's profile, nor the Studio
  account's, whose settings are written the same way) and starts that client at boot, without
  a sign-in and without administrator rights (task **Foundry lanes client**).
  The admin account runs no Foundry Client any more: its sign-in entry is removed and a client
  it still runs is stopped. Your edits to the admin account's old `client.toml` do not carry over
  (the Kilo and OpenCode server passwords do: they are in `C:\Foundry\secrets\lane`). Task
  Scheduler needs "Log on as a batch job" for that account (a local policy can deny it). When a
  run moves Foundry to a new release while a client runs, it stops that client first (only when
  the slot is idle: `foundry-slot idle`; busy, the run stops there and leaves Foundry and the client as they were), moves
  Foundry itself and starts the client again. `foundry_client doctor --platform` at the end runs
  as the admin account, so its warnings about Kilo and OpenCode on the PATH do not apply to the
  lanes account's client;
- writes `LANES_USER` into `slot.env`, and tells the router (the slot setting
  `lanes_user`, shown as **Lanes account** in the slot's Settings on Access → Machines; it needs
  coordinators of v0.181.347 or newer). Since v0.181.351 an admin changes the lanes account on
  Access -> Machines first; then run the installer with the new one. A lanes account changed
  since the last run loses what that run gave it here and its client stops; disable the old account (`net user <old>
  /active:no`): it may still log in with keys in its own `~\.ssh`. A re-run whose settings or key
  change restarts the lanes and Studio clients only while the slot is idle (else they take them
  at their next start, and the run says so).

The coordinator then runs, as the lanes account at the slot's address, everything that ran "in
the slot": the gate's `slot-checkout` and pipeline, stop-playtest, resync, the lane store's
pushes and fetches, the lane tunnel and the lanes' secrets (the gate's own `slots run` process
gets the account on its command line, `--lanes-user`). A Windows slot reached over ssh with no
lanes account (or the admin account named as one) gets no work at all and nothing runs as its
admin in its place: slot fill passes it over, `tracks create --slot`, `set-slot`, a lane, the
lane store and the gate refuse it, naming `-LanesUser`, the lane tunnel leaves it out, and a
bound track's Studio MCP servers are switched off (patched back once it has its lanes account).
With the Studio gate on its reseed waits until the installer reports the account; without it
the slot stays manual until then. The admin's reseed never touches the lanes account's client:
the next checkout, as that account, points its Rojo at the new game. Each account's pull of
the slot's settings keeps its own copy (the shared secrets folder's "unchanged" answer counts
only for the account that made the last full pull). The reseed's doctor runs as the
admin account (it reads Studio's process, which another standard account cannot), and the push
it checks for a game that pushes its scripts runs as the lanes account (`foundry-slot
push-check`). The admin's doctor with `--sync mcp_push` fails its push line on a slot with a
lanes account, naming `push-check`.

What the lanes account can still reach: what its lanes key pulls (the lane keys, the slot's
place; v0.181.351: it no longer reads the slot key), the game copies and lane stores of every
game on this slot, its own profile, and the relay file's token, which drives the Studio MCP servers in the Studio account's session (Luau
in Studio, signed in as the owner's Roblox account: by design, the gate and the lanes need it).
It cannot change what SYSTEM or the elevated admin run (`C:\Foundry\app`, `venv`, `bin`, `npm`,
the slot's Foundry checkout, `slot.env`), nor the Studio account's files. Not checked by the
installer: a hard link it made in `C:\Foundry\secrets` to a file it cannot write (current
Windows refuses one without write access to the target; check it in the pilot). It cannot read
the Studio account's password (below).

**http and the LAN (D63).** A Windows slot works with an http router (Victor's decision D63). On http, a peer on the LAN can fake the answer of the slot's key task (it runs as SYSTEM every 5 minutes) and so get admin ssh on the slot, and the slot key travels unencrypted. An https router with a pinned fingerprint (`-Fingerprint <SHA-256>`) closes both.

**Hardening (v0.181.351).** The audit before D62 found ways for the lanes account and the Studio
account to reach what the elevated admin and SYSTEM run, or to speak for the slot. The installer
now:

- **ssh.** Writes a managed block at the very top of `sshd_config`, before any `Match` (between
  `# foundry-global begin` and `# foundry-global end`): `AllowUsers "<admin>" "<lanes account>"`,
  `PasswordAuthentication no` and `ChallengeResponseAuthentication no` (not
  `KbdInteractiveAuthentication`, which OpenSSH before 8.7 does not know; newer releases read the
  old name as its alias). Only the admin account and the lanes account log in over ssh, and only
  with a key: the Studio account and every other account can no longer ssh, whatever keys they
  keep in their own `~\.ssh`. The names are lower case, quoted and checked. `sshd -t` checks the
  file. Then, on every run, `sshd -T -C user=<account>,host=localhost,addr=127.0.0.1` shows what
  sshd will use for the admin and for the lanes account, with every `Match` block applied: no
  password, no keyboard-interactive login, no other allowed account (an `AllowUsers` line of your
  own adds to the list). Anything else, or `sshd -T` failing, stops the run; when this run changed
  the file, it is put back as it was. The lanes account's `Match User` block stays.
- **The admin account the coordinator uses.** The router's enrolment and repair answers name the
  slot's admin account (`ssh_user`, the slot's ssh user on Access -> Machines). Right after the
  enrolment, before the spec check and before sshd is touched, the installer compares it with the
  account it runs as. Another account stops the run, naming both: `AllowUsers` would lock the
  coordinator out. Run the installer as that account, or have an admin change the slot's admin
  account on Access -> Machines. An answer without `ssh_user` (a router older than v0.181.351)
  stops it too.
- **Standard accounts only.** `-LanesUser` and `-StudioUser` pass only when
  `account-check.ps1 -User <name>` says `standard`. It reads the privileged local groups by their
  SID (Administrators, Power Users, Account Operators, Server Operators, Print Operators, Backup
  Operators, Hyper-V Administrators, Storage Replica Administrators). It also reads, through the
  LSA (`LsaEnumerateAccountRights`), the rights of the account and of every group it carries
  (Everyone, Authenticated Users, INTERACTIVE, BATCH, NETWORK and the other groups a sign-in adds,
  and each local group holding one of them): SeImpersonate, SeBackup, SeRestore, SeDebug,
  SeTakeOwnership, SeLoadDriver, SeManageVolume, SeTcb, SeCreateToken, SeAssignPrimaryToken or
  SeRelabel gives `admin: right <name>` (with `through <group>` when a group holds it). The
  account must exist, be local and be enabled. It answers exactly one line: `standard` (exit 0),
  `admin: <group>` or `admin: right <name>` (exit 3), or `unknown: <reason>` (exit 4); the
  installer, like `foundry-slot status`, takes only an answer of one line. A group that holds
  another group (Everyone, Authenticated Users, INTERACTIVE, Users, a domain group) or a member
  that cannot be resolved gives `unknown`, because membership through it cannot be ruled out: on
  a PC joined to a domain or to Entra ID, Domain Admins or an Entra role in Administrators does
  that, and so does an orphaned SID left in Administrators. A group or the rights that cannot be
  read give `unknown` too. The installer copies it into
  `C:\Foundry\bin`; `foundry-slot status` prints its line for the lanes account
  (`lanes-account: <name> <verdict>`), and the coordinator gives the slot lane work only while it
  says `standard`.
- **The lanes key.** The lanes account no longer reads `slot-key.txt` (an earlier release's grant
  goes on the next run; the run then ends with "make a new code on Access -> Machines and run this
  again: the old slot key was readable by the lanes account", since the key itself did not
  change). After `/ready` the installer asks the router for the lanes account's own
  key (`POST /v1/foundry/secrets/lanes-key`, with the slot key) and writes it to
  `C:\Foundry\studio-slot\lanes-key.txt`. That key only pulls the slot's secrets: the router
  refuses it everywhere else (`/ready`, host keys, the enrolment, the keys). Each run makes a new
  one and the router revokes the old one. The lanes account's `slot-secrets` uses that file.
- **Key files.** `slot-key.txt` and `lanes-key.txt` are owned by administrators, inherit nothing,
  and give administrators and SYSTEM full control (the lanes key: the lanes account read). They are
  made in a new folder only administrators and SYSTEM open and then moved into place, so no other
  account can read them even for a moment. The lanes client's `client-secrets.json` is written the
  same way.
- **The admin's pulls.** The admin's pulls of the slot's secrets (the installer's, `foundry-slot`'s)
  go to `C:\Foundry\studio-slot\admin-secrets`, which only administrators and SYSTEM may open.
  The elevated `slot-secrets.py` never reads a manifest the lanes account may rewrite.
  `C:\Foundry\secrets` is the lanes account's: its own pulls with its lanes key. `slot-secrets`
  takes both folders from the slot's root (`<root>/admin-secrets` and `<root>/../secrets`).
- **No rights on the folders themselves.** On `lanes`, `studio-slot\work`, `studio-slot\state` (the
  lanes account) and `studio-slot\relay` (the Studio account) the account gets only list, read,
  add a file and add a folder on the folder itself: no DELETE and no WRITE_DAC, so it cannot
  replace the folder or make it a junction. Below it, Modify, by inheritance only. Each grant runs
  right after a link check of that folder (the relay folder too), and every `icacls` there passes
  `/L` (it acts on a link, never on its target).
- **Never an empty folder.** Each of those four folders holds `.foundry-keep`, owned by
  administrators and inheriting nothing (administrators and SYSTEM full, Users read). The account
  has no DELETE on it and no delete-child on the folder, so the folder is never empty and cannot
  be made a junction. The account still makes, replaces and removes its own files and folders
  below (game copies, lane stores and worktrees, marks, the relay file). `foundry-slot reseed`
  refuses a `state` folder that is a link.
- **No hard links.** `/L` does not cover a hard link: an elevated `icacls` on one name changes the
  file behind all its names. Before every recursive `icacls` on a folder another account writes
  in (`lanes`, `secrets` and its `/reset`, `studio-slot\work`, `studio-slot\state`,
  `studio-slot\relay`, inside the owner walks of `C:\Foundry` too, and the clean-up of an
  earlier lanes account), and
  before the slot key's own entries are trimmed, the installer reads each file's link count (on a
  handle that never follows a link, as `studio-reset.ps1` does). A count other than 1, or one
  that cannot be read, stops the run, naming the file; its permissions are not changed.
- **Values from the router.** Its release must be `n.n.n` before it goes into a URL (the router's
  own installer) or a git tag. The slot, the project, the game and the certificate fingerprint are
  checked right after the enrolment, before any use.
- **Exact versions.** pip itself is pinned, and Foundry's dependencies are installed with a
  constraints file: the release's `requirements.txt` lines with an exact version, plus the
  installer's own pins for the client's dependencies (keyring, pystray, pillow, tomli-w, msgpack,
  psutil, mcp). Kilo and OpenCode are installed at their exact versions after the registry's
  integrity check; Kilo with `--ignore-scripts` (its install script does nothing on Windows).
- **The key sync.** The task "Foundry slot keys" writes the lanes account's keys only to
  `C:\ProgramData\ssh\foundry_lanes_keys`; a `slot.json` naming another file is refused.
- **What the router keeps (v0.181.351).** The slot's lanes account is set by its first `/ready`;
  after that the slot key cannot change it (`/ready` answers 409 and the installer stops). To
  change the lanes account, an admin changes it on Access -> Machines first (the slot's
  Settings), then you run the installer with the new `-LanesUser`. A slot an admin switched off
  stays off through installer runs (the installer says so). The installer reads the router's
  lanes account (`settings.lanes_user` in the enrolment or repair answer) right after the
  enrolment: another one than `-LanesUser` stops the run there, before ssh, the folders or the
  clients change, naming the Access -> Machines fix. The slot's ssh host keys are the
  first ones it reported: after Windows is reinstalled, its new keys wait for an admin. Accept
  them on Access -> Machines -> the slot's Settings, after comparing the fingerprints shown there
  with `ssh-keygen -lf C:\ProgramData\ssh\ssh_host_ed25519_key.pub` (and the other key types) on
  the slot. The key sync logs the router's note meanwhile; the coordinator keeps using the
  accepted keys.

Known: OpenCode's npm package needs its install script (it copies the Windows binary over a
placeholder), so that script still runs as the elevated admin, at OpenCode's exact version. The
dependencies of the pinned pip and npm packages are not pinned (no lock file with hashes yet).
An https router with `-Fingerprint` is still not required: with an http router a LAN peer can
still answer the key sync (the audit's H3, Victor's decision). The link and link-count walks run
right before each `icacls`, not inside it: a link the account makes in the moment between them is
not seen (as for junctions since v0.181.347).

**A Windows slot given to another user (v0.181.348, D61; v0.181.353 and v0.181.354, D62).**
Since v0.181.354 the router lets a Windows slot move to another user's project (Assign to, admin
only). The move is refused unless:

- the slot runs Studio gates and has its lanes account, and has no lanes (or lane keys): as on a
  Linux slot, its lanes account runs the new owner's gates and could read every project's lane
  store;
- every coordinator of the new project online is of v0.181.354 or newer (it declares
  `profile_reset`);
- a coordinator of the slot's current project read the slot's status in the last 3 hours and
  saw its scripts at v0.181.354 or newer (run `install\slot.ps1 -Repair` on it, as its
  administrator, when they are older; when that project has no coordinator online, start it,
  or remove the slot, run the installer and add it again for the new owner);
- unless `secrets.allow_http` is on, every coordinator of the new project online reached the
  router over https or from the router's own PC (the router records how each heartbeat came,
  from its connection, never from a header): the new slot key is handed out only that way;
- Access → Secrets is unlocked (the slot's new key is kept there until the slot has it);
- the new project's `studio_sync` is not `manual` (the relay refuses the script-edit tools on a
  Windows slot, D64: set it to `rojo` or `mcp_push`; the coordinator refuses to bind such a
  slot too, and the board says why).

At the move the router gives the slot key a new value at once (the old one stops working,
whoever held it) and turns the slot's lanes key off. It keeps the new value encrypted in its
secret store, served by no pull, and hands it only to the new project's coordinator when it
stages the Studio password for that sign-in. No new code is needed. Only the key a coordinator
of the project heart-beats with (or an orchestration key that names the project) may stage or
confirm, only while that sign-in's reset is due, and a confirm counts only for the sign-in it
was staged for.

The new project's coordinator:

- makes a new random password (five groups of four letters and digits), stores it on the router
  as pending (Access → Secrets must be unlocked: while it is locked nothing runs on the slot and
  the reseed says so), and runs `foundry-slot reseed --signout` as the admin account with three
  lines on its standard input (never on a command line or in a file): the password, the
  attempt's id, and the slot's new key (or `-`, always with `--studio-only`). The reset prints
  `studio password: set for <account> (attempt <id>)`, and the coordinator counts only that line
  with its own attempt's id (v0.181.354), and counts the slot signed out only when the reseed
  ends with no error;
- `foundry-slot` checks what the reseed needs (the router's address, `slot-secrets`), then runs
  `C:\Foundry\bin\studio-reset.ps1` with Windows PowerShell (elevated, under the slot lock and
  only when the slot is idle; one reset at a time: a later one waits up to 10 minutes for an
  earlier one still running). It disables the Studio account and the
  lanes account (so nothing of theirs runs, signs in or logs in over ssh while the elevated
  script removes files), logs off their sessions (a session whose desktop is another account's
  keeps running; only their processes there end) and ends every process of theirs (the lanes
  account's client, Kilo, OpenCode and Rojo too). It sets the Studio account's password (never
  expiring: the old Credential Manager entries, Roblox's sign-in among them, can no longer be
  read), removes Roblox's sign-in and AutoSave files from its profile
  (`AppData\Local\Roblox\LocalStorage`, `AppData\Local\Roblox\RobloxStudio\AutoSaves`,
  `Documents\ROBLOX\AutoSaves`; a link on the way stops it, a link inside is removed as a link,
  never followed), removes the old owner's lane stores (`C:\Foundry\lanes\*`), game copies
  (`studio-slot\work\*`) and game mirrors (`studio-slot\<Game>.git`, not `foundry.git`; the
  reseed makes the new game's again), closes the lane store and the game copies' folder to the
  Studio account (it may not read them), and enables both accounts again (an account an admin
  had disabled stays disabled). Before v0.181.353 it then started the lanes account's client;
  now that waits for account-setup (below). A file or folder there
  closed to administrators is taken back first (`icacls /setowner /L`). What the reset disabled
  is marked in `HKLM\SOFTWARE\Foundry\StudioReset`, so a retry enables it again. A failure
  once an account was disabled leaves it disabled until a reset completes (the reseed names the
  accounts; a refusal before that says the account was not changed), and the slot's project does
  not change. A reset done and confirmed counts even when a later step of that reseed fails (it
  is not done twice). A slot left half reset (its reseed dropped, both accounts disabled): as its
  administrator, `Enable-LocalUser -SID <sid>` for each SID named in
  `HKLM\SOFTWARE\Foundry\StudioReset`, then remove that key;
- v0.181.353 (D62): on a change of user (never for `--studio-only`) the reset also gives both
  accounts a **fresh profile**. It keeps both accounts and their SIDs (every permission, task and
  ssh rule is bound to them). It then:
  - sets a new random password for the lanes account too (never shown: it signs in by key and by
    the boot task only);
  - deletes both profiles once Windows has unloaded them (up to 60 s after the logoff), with its
    own walk (a link inside goes as a link, never followed; a file with a second name loses only
    that name, its attributes never changed), then lets Windows finish its own removal of the
    profile (`Win32_UserProfile`; a failure there is a warning) and removes what is left of
    their `ProfileList` entries. A `<SID>.bak` entry's folder (a profile Windows set aside) goes
    the same way.
    That takes their registry (Run keys, Environment, shell folders), Startup, Credential
    Manager and DPAPI keys, Studio's install, plugins, logs and `mcp.bat`, npm caches,
    `.gitconfig`, `.ssh`, shell profiles, Kilo and OpenCode stores and Git Credential Manager
    tokens. A profile path that is not a real folder directly in the profiles folder stops it;
  - removes the scheduled tasks either account runs as, except "Foundry lanes client" and
    "Foundry Studio client" in the Task Scheduler's root folder, each kept only while it runs
    as its own account the venv's python with the installer's arguments and folder (any other
    task by those names goes too), and every BITS job either account owns (a BITS job's notify
    command would run as it at its next logon; removed by a one-shot task as SYSTEM, since BITS
    refuses an ssh logon);
  - removes each account's Recycle Bin folder (`<drive>:\$Recycle.Bin\<SID>`) on every fixed
    drive (a `$Recycle.Bin` that is a link is removed as a link);
  - removes what either account owns in `C:\Users\Public`, `C:\ProgramData` and
    `C:\Windows\Temp` (never through a link; an item it cannot read is skipped and counted);
  - empties `C:\Foundry\secrets` (with `lane\`), `studio-slot\state`, the relay folder and the
    Rokit home (their `.foundry-keep` stays). With the lane stores, game copies and mirrors, every
    folder another account writes in is then empty, so no permission either set below them stays;
  - turns auto-logon off when it names either account (its stored password goes);
  - makes both profiles again (empty) and marks the setup as due (`SetupDue` in
    `HKLM\SOFTWARE\Foundry\StudioReset`). It prints `studio-reset: profiles reset for <studio>
    and <lanes>`. It no longer starts the lanes account's client: that waits for its settings.
  After its settings pull, `foundry-slot reseed` runs `C:\Foundry\bin\account-setup.ps1` while
  the setup is due (also on a later try, if a step failed before it): the installer's
  per-account setup again, from what the installer recorded in `C:\Foundry\studio-slot\account-
  setup` (only administrators read it). New Kilo and OpenCode server passwords and the Foundry
  keys go in `secrets\lane\client-secrets.json`; both accounts' client settings are written
  again by each account itself, every value the installer's (an edit the old owner made does not
  stay); the Studio account's names the new owner's place, universe and never-sync places, from
  the settings the reseed just pulled. As the lanes account it also writes again its
  safe.directory line (its own `~\.gitconfig`: only that account trusts C:\Foundry's git
  folders) and its `ROKIT_ROOT` and user Path (`C:\Foundry\studio-slot\rokit\bin` and
  `C:\Foundry\tools` first), so its client's Rojo, the lanes' tools and the gate's commands find
  Rokit's tools. It first checks that both accounts are enabled and that the two kept tasks run
  the venv's python as their own account, with the installer's arguments, folder and logon type
  (else it stops, naming the fix). Then the lanes
  account's client starts. What it could not do (a lanes model key not there yet: press Lanes:
  on) is a `account-setup: warning:` line, which the
  coordinator keeps in the reseed record and the heartbeat and sends to the Lead as a notice.
  v0.181.354: once Lanes is on, the coordinator's upkeep runs `foundry-slot lane-keys` on the
  idle slot (at most once an hour while the warnings stand; `slot-keep <project> lane-keys
  --slot <id>` at once): the admin's settings pull, then `account-setup.ps1 -KeysOnly`, which
  writes only the Foundry keys in `client-secrets.json` again and restarts the lanes client when
  they changed. No installer run is needed. The reseed prints
  `reseed: <studio> and <lanes> set up again (fresh profiles)`, and the coordinator keeps that in
  the reseed record (`profiles_reset`) and an event (`slot_profiles_reset`).
  The new owner installs Roblox Studio in the Studio account (its profile is new), then signs in.
- v0.181.354 (D62 part 2): when a new slot key came, `foundry-slot` writes it to
  `C:\Foundry\studio-slot\slot-key.txt` (through a folder only administrators open) before
  its settings pull and prints `reseed: slot key written`; the coordinator then confirms it and
  the router drops its copy. account-setup makes the lanes key again with it
  (`account-setup: lanes key made again`; the lanes account reads only `lanes-key.txt`). A full
  reset also removes both accounts' per-user Store app registrations (a failure is a warning).
  Every reseed of a slot with a Studio account writes the Studio account's place, universe and
  never-sync places again from the pull (`account-setup.ps1 -PlaceOnly`), since the relay's
  reopen opens only that place. A new game mirror the reseed makes is closed at once
  (administrators and SYSTEM; the lanes account reads). The busy check before a full reset (and
  the installer's idle check and `lane-keys`) counts only the admin's processes, so a process
  the old owner's code left cannot hold the slot; every other busy check counts every
  account's. The coordinator reads the slot's scripts release itself (`foundry-slot status`)
  before a reset when it has not read it, and never resets a slot whose scripts are older
  than v0.181.354.
- confirms the password on the router once the slot said it was set (a confirm sent again
  gets the same answer). One the router never confirmed does not count: the next try resets
  the account again with a new password. Until then the slot's Settings show admins the
  pending password too (a reset whose end the coordinator never heard may have set it).
- does the same again later when the account check finds Studio signed in to another Roblox
  account than the owner's, for the Studio account only (`--studio-only`: the lanes account, its
  lane stores and the game copies are the owner's and stay); one that fails or whose confirm is
  lost is tried again by the next reseed. Once the slot set the new password the sign-in is
  pending again, so the owner is told on the Inbox. The password is stored and confirmed only with an orchestration key the project allows
  that is not a user's (an admin's coordinator), and only while a coordinator of the project
  that resets Studio accounts is online.

Then the owner signs in. The Inbox's **Sign-in** item says to connect with Remote Desktop to the
slot's address as its Studio account, to take the password from **My account → My slots →
Studio password** (the item never holds the password), and (v0.181.353) to install Roblox
Studio in that account first: its profile is new. There the slot's new owner sees it, only
for this sign-in (at most 6 a minute; each showing is an event, without the value). Admins see it
in the slot's Settings on Access → Machines (**Show the Studio password**, each showing an
event too; only with an admin's sign-in or an admin-scoped key, whatever the router's admin
protection). A shown password leaves the page after two minutes. It is never in a log,
an event, an Inbox item or a pull with the slot key or a lane key; on the slot it passes only on
standard input, so the lanes account cannot read it. Removing the slot drops it. Signed in to
Windows, the owner starts Studio and signs in to Roblox; the account check then passes as on a
Linux slot. Until then the relay not answering after the reset counts as the sign-in, not as an
error.

The installer (v0.181.348) writes `STUDIO_USER` into `slot.env`, copies `studio-reset.ps1` to
`C:\Foundry\bin`, closes the lane store, the game copies and the game mirrors to the Studio
account at install time too, and warns when that account is not in Remote Desktop Users (add it:
`net localgroup "Remote Desktop Users" <account> /add`). Run it again on a slot set up before:
until then its `reseed --signout` fails, naming the installer.

Not reset (v0.181.353): files either account owns elsewhere than its profile, the three folders
above and `C:\Foundry` (other folders of `C:\`, other drives), and a Documents folder redirected
out of the profile (OneDrive backup): the accounts keep their SIDs, so they still own them. An
auto-logon password stored as an LSA secret (Sysinternals Autologon) stays until auto-logon is set
again. Per-user Store app registrations are removed since v0.181.354. The Rojo server the lanes
account runs answers any account on the slot over 127.0.0.1 (Studio connects to it; D65,
accepted). Since v0.181.354 the client checks that what listens on Rojo's port is its own rojo:
another account's process there is never used, and a listener that is not its own after the
start stops its Rojo (the component's status and `rojo.log` name the process).

**What the installer changes in v0.181.354.** The lane store, the game copies, `state`, the Rokit
home and the game mirrors inherit nothing from `C:\Foundry`: only administrators, SYSTEM and the
lanes account reach them (it reads the mirrors only), and other accounts no longer read them. In
`state` the lanes account only adds files (it can neither make folders nor delete or replace the
folder). `slot.json` keeps the Studio account: a run naming another Studio account, or none, takes
the old one's relay grants, client and task away. `slot.json` is read only after `C:\Foundry` is
locked and its owners checked, and each value it holds is checked (a hand edit that breaks a
value stops the run, naming it). The installer holds the slot lock from the release move to the
client restarts (it waits up to 5 minutes for a gate or reseed to end). The https certificate
question shows on the console. The installer keeps exactly the workstation keys the key sync keeps.

**Pilot checks after a change of user (v0.181.354).** Both profiles are new (`C:\Users\<account>`
made at the reset's time); the reseed record shows `profiles_reset`; `Get-BitsTransfer -AllUsers`
lists no job of either account; `Get-AppxPackage -User <sid>` lists none of the old owner's apps;
the lanes account's `echo $env:ROKIT_ROOT` (ssh and its client's log) names
`C:\Foundry\studio-slot\rokit`; the old slot key is refused (Access → Keys shows it rotated) and
the slot pulls with the new one; `lanes-key.txt` is new; a reopen of another place is refused
(`relay-tools:` counts it as `reopen`); the new owner installs Roblox Studio and signs in.

Checks for the pilot: a Group Policy execution policy (AllSigned, RemoteSigned with this file
marked as downloaded) wins over `-ExecutionPolicy Bypass` and stops the reset; PowerShell module
logging is not needed for anything here (the password is built without a cmdlet parameter,
but check the slot's PowerShell log once after a reset).

**The router's copy of the installer is checked (v0.181.356).** Before it asks for the code, the
Windows installer fetches the router's own copy of itself and its `pins.env`, as before. It now
checks both against the release's `SHA256SUMS` before that copy runs (it runs elevated, and its
`pins.env` picks the tool versions and pinned hashes): a mismatch stops, nothing changed.
`install/slot.ps1` is in `SHA256SUMS` from v0.181.356 on: for those releases a sum that cannot be
read (network, rate limit, the half hour after a tag) stops the installer too;
`FOUNDRY_SETUP_SHA256=<hex>` pins the copy's hash by hand and `FOUNDRY_ALLOW_UNVERIFIED=1` runs it
unchecked with a loud warning (the downloaded `pins.env` is then left out). The slot's own
upgrade (`-Unattended`) never takes either: it stops. A router on a release before v0.181.356
publishes no sum for `slot.ps1`: a run by hand says so and runs its copy on GitHub's TLS alone,
as before (its `pins.env` is still checked); the slot's own upgrade stops there.

**Check the `slot.ps1` you download by hand.** As the slot's administrator, in PowerShell run as
administrator, with `<release>` the router's release (v0.181.356 or later):

    cd $env:TEMP
    Invoke-WebRequest -UseBasicParsing https://raw.githubusercontent.com/Vipast82/foundry-router/v<release>/install/slot.ps1 -OutFile slot.ps1
    Invoke-WebRequest -UseBasicParsing https://github.com/Vipast82/foundry-router/releases/download/v<release>/SHA256SUMS -OutFile SHA256SUMS
    (Get-FileHash -Algorithm SHA256 .\slot.ps1).Hash -eq (Select-String -Path .\SHA256SUMS -Pattern '^([0-9a-f]{64})  install/slot\.ps1$').Matches[0].Groups[1].Value

The last line must print `True` (the SHA-256 of your copy equals the `install/slot.ps1` line of
that release's `SHA256SUMS`); anything else (`False`, or an error because there is no such line)
means do not run it. **The pilot's first repair by hand uses a `slot.ps1` of v0.181.356 or later,
checked this way.** From then on every installer run (by hand or the slot's own upgrade) checks the
router's copy before running it, so no slot ever runs an unchecked upgrade: a slot repaired with
an older installer (v0.181.355 checks nothing) would run its next upgrade's copy unchecked once.

**Upkeep, specs and the Studio version (v0.181.349, D49 W4).**

- **spec-check.** `foundry-slot spec-check [--slots n] [--new] [--json]` runs on a Windows slot
  too, as the admin account only (refused as the lanes account). It is the Linux one's twin: the
  same thresholds and defaults, the same rows, exit 4 below a minimum, 40 GB free with `--new`.
  It reads `C:\Foundry\specs.json` and writes `C:\Foundry\specs-result.json`. Each hour the
  coordinator's upkeep runs it itself on a Windows slot, idle or not, and Fleet shows the result. Since
  v0.181.424 it runs a Linux slot's too, in every round (ten minutes), with a limit of 15 seconds,
  and a Windows slot's again when it answers after it was away. When a check does not run, the last result stays.
  The installer runs the same check right after its tools and the enrolment, before ssh, the
  accounts and the lanes and Studio grants. Only the lock of `C:\Foundry` comes first: the
  installer locks it (administrators and SYSTEM write, other accounts read) as soon as it makes
  or finds it, so a run stopped by the check never leaves it writable by other accounts. It
  saves the router's values in `C:\Foundry\specs.json`. A router that sends none
  leaves an earlier `specs.json` in place; the defaults apply only when there is none.
  Below a minimum a new slot stops, naming the LOW lines; run it again with the same
  options plus `-Repair -InstallAnyway` to go on (no new code is needed: the slot keeps its
  enrolment; give `-StudioUser` again: the installer does not keep it). A check that does not
  run (the release's copy cannot be cloned, or python fails) stops a new slot too, naming
  `-InstallAnyway`. A slot already in service only warns in both cases. The check runs in the
  run's private temp folder. It uses `C:\Foundry`'s own python only once a run of the
  installer went to the end on this PC (a mark in `HKLM\SOFTWARE\Foundry\StudioSlot`, which
  only administrators write); before that, files found in `C:\Foundry` may have been put there
  by any account, and the check runs with the python the installer just installed and a fresh
  copy of the release.
- **Owner check before the first complete run.** The mark protects more than the spec check.
  Steps 4 and 5 reuse what they find, as the elevated admin: an existing `app\.git` (its hooks,
  `core.fsmonitor`), the venv's python (pip), the game and Foundry mirrors and
  `studio-slot\foundry`. `C:\` lets any account make folders, so a standard account that signed
  in before the first run could have made them. The early lock runs in this order. First the
  link checks. Then the DACL of `C:\Foundry` itself (not `/T`): nothing inherited from `C:\`,
  Administrators and SYSTEM full, Users read. From here no other account makes anything in it,
  and a DACL change keeps every owner. Then the owners. The owner of `C:\Foundry` itself is
  always checked, also when it is empty. With no mark and a `C:\Foundry` that is not empty, the
  installer also walks every item, before its first `/setowner` (which would hide who made
  what). Then the `/setowner`. The walk uses `\\?\` paths and never follows a link (the link
  check of the lanes account's folders runs first). Each item's owner, and the root's, must be
  Administrators, SYSTEM, TrustedInstaller or the account running the installer. Below `lanes`, `secrets`, `studio-slot\work` and
  `studio-slot\state` the lanes account is allowed too, and below `studio-slot\relay` the
  Studio account, but only when this run names them (`-LanesUser`, `-StudioUser`): an account
  read from `slot.json` is never trusted here, since any account could have written that file.
  A link, an owner that cannot be read and a folder that cannot be listed count as well. Any
  such item stops the run. It names up to 10 of them with their owners and says: check them,
  remove `C:\Foundry` (or move it aside) and run again. Removing it removes the slot's
  enrolment too, so a new code is needed. A slot installed before v0.181.349 passes when run
  with `-LanesUser` and `-StudioUser` as the runbook says: step 5 made every item
  administrators' on each run, and since then only those accounts wrote there. It gets the mark
  at the end of this run. The mark is bound to the folder: it holds the creation time of
  `C:\Foundry` (`RootCreated`, UTC ticks). It counts only when `C:\Foundry` was there before the
  run, is owned by Administrators or SYSTEM, and has that creation time. A `C:\Foundry` removed
  and made again (by any account) has no mark, so its owners are checked as on a first run.
  With the mark, the early lock sets the owner of `C:\Foundry` itself only; step 5 still sets
  it on every item. A mark that cannot be written only warns: the run is done, and the next run
  checks the owners again.
- **Studio version.** `foundry-slot status` prints `studio: running since <t>, version <v>`
  (`version ?` when it cannot be read), and `doctor` prints an information line
  `ok studio-version: <v>` (never a FAIL). Fleet shows it on the slot's row.
- **Scripts line.** The installer writes its release into `C:\Foundry\bin\.release` (since
  v0.181.354 only at the end of a complete run: a run that stops part way leaves none, and
  the slot reads `scripts: unknown`).
  `foundry-slot status` prints `scripts: v<release>` (or `scripts: unknown`). Fleet shows it.
  Fleet and the board say the scripts are behind when they are older than the last release that
  changed the Windows slot scripts (not every Foundry release; most leave them as they are), or
  carry no release mark: run `install\slot.ps1 -Repair` on the slot as its administrator when it
  is idle (give `-StudioUser` again). The runbook's "After a Foundry release" has the steps.
- **slot-keep image.** Refused on a Windows slot, which has no image. Its tools' pins move when
  `install\slot.ps1` runs again on it, as its administrator.

**A Windows slot upgrades itself (v0.181.355).** A slot whose scripts are behind can run its own
repair, so its owner no longer has to sign in and run `install\slot.ps1 -Repair` by hand. It is
off until the project setting `slot_auto_upgrade` is on (Project settings; admin only; it ships
off). A slot older than v0.181.355 has no `upgrade` verb: run `-Repair` by hand on it once. That
repair by hand uses a `slot.ps1` of v0.181.356 or later checked against its release's
`SHA256SUMS` ("Check the `slot.ps1` you download by hand", above), so the slot's installer checks
every later upgrade.

- **What runs.** The whole repair, not only the scripts: the scripts in `C:\Foundry\bin` call code
  in `C:\Foundry\app`, which almost every release changes. The coordinator already logs in to the
  slot as its administrator, so the repair adds no right. The installer runs the router's own copy
  of itself, so the slot ends at the router's release.
- **When.** With the setting on, the coordinator's upkeep starts it on an idle remote Windows slot
  whose scripts are at v0.181.355 or newer but behind. Never while a track, a lock, a reseed, a
  move, a sign-in confirm or lane-keys holds the slot. At most once in 6 hours per slot and
  release, 24 hours after a failure, an hour after a busy answer. `slot-keep <project> upgrade
  --slot <id>` starts one by hand, whatever the setting.
- **`foundry-slot upgrade`** (as the administrator, elevated; refused as the lanes account). It
  answers one line: `upgrade: started` (exit 0), `upgrade: running since <time>` (exit 0, nothing
  new), `upgrade: busy <reason>` (exit 3) or `upgrade: FAIL <why>` (exit 1). It writes
  `C:\Foundry\studio-slot\upgrade.json`, the busy marker `studio-slot\slot-busy.upgrade`, and a
  one-shot scheduled task "Foundry slot upgrade" that runs as the administrator (S4U, highest,
  a 3-hour limit). A task is used because the installer restarts sshd and the clients, which
  would end the ssh session that started it.
- **The task** (`C:\Foundry\bin\slot-upgrade.ps1`) reads `studio-slot\slot.json` and runs
  `C:\Foundry\app\install\slot.ps1 -Repair -Unattended` with the lanes and Studio accounts kept
  there, with no profile and an empty standard input. It renews the busy marker each minute, then
  writes the result: `ok` only when the installer exited 0 and wrote a new `bin\.release`, else
  `failed` with the installer's last line. The last run's output is in
  `C:\Foundry\studio-slot\upgrade.log`. Both files are administrators-only. A task by that name
  that the administrator did not make is never counted as the upgrade and is removed at the next
  start.
- **`-Unattended`** (only with `-Repair`). Every question stops the run with a line naming the
  repair by hand, instead of waiting for an answer; the certificate question too. The run also
  stops before it changes anything when the router's release cannot be read, or is not newer
  than the slot's `bin\.release` (it only upgrades).
- **While it runs.** Every busy check, gate and reseed on the slot sees the marker ("upgrade
  runs"), and every `foundry-slot reseed` refuses (`busy: upgrade runs`, exit 3). The coordinator
  treats the slot as busy for the fill, reseeds, `tracks create --slot`, `set-slot` and the main
  Studio's gate, and keeps its lanes-account check. The router refuses a move of the slot to
  another user ("its upgrade runs").
- **The status line.** `foundry-slot status` prints `upgrade: <state> <time>[ rc <n>][ to
  v<release>][: <last line>]` (started, running, ok, failed) or `upgrade: none`, after its
  `scripts:` line. A start whose task never ran reads as failed after 5 minutes; a run with no
  task after 2 hours reads `failed <time>: stopped part way`.
- **What reaches you.** Fleet shows "upgrading", "upgraded" or "upgrade failed" on the slot's
  row. A failed upgrade is a Fleet warning and one notice to the Lead per attempt, while the
  scripts are still behind; it names the fix (`install\slot.ps1 -Repair` by hand as the slot's
  administrator, and the log). The installer's last line is shown last and quoted as slot output:
  another account can choose the name of a link the installer stops on. A slot that stops
  answering after its upgrade started is told once, after 3 hours 30 minutes.

## Moving a slot from this PC to Proxmox (slot-1)

1. Access → Machines → Add a Studio slot: `slot-1`, the LXC's IP, the **same** place
   (`116058790793121`). The local `[slots.slot-1]` in `project.toml` is overridden by the router's
   settings.
2. Stop the PC's container **before** the installer finishes: one place opens in one Studio only.
   No track may be running a gate in it.

       docker stop studio-slot-poc

3. Run `create-slot-lxc.sh` on the Proxmox host, then sign Studio in.
4. When Access → Machines shows slot-1 **connected**, remove the old container and its volume:
   `docker rm studio-slot-poc` and `docker volume rm studio-slot_studio-home`.

## Troubleshooting

| Message | Fix |
|---|---|
| "the router refused the code: …expired / already used" | Access → Machines → **New code** |
| "cannot reach the router" | from the slot, try `curl http://<router>:11435/health`; check the IP, gateway and DNS |
| "Docker does not start" | the LXC needs `features: nesting=1,keyctl=1` (create-slot-lxc.sh sets it) |
| build fails | `/srv/studio-slot/build.log`; re-run the installer after fixing (no code needed: press Enter), or `foundry-slot update` |
| "only N GB free on ...'s disk" | free space (`slot-keep <project> clean --slot <id> --yes` from the workstation; an idle slot is also cleaned once a day, `slot_cleanup`), give the LXC a bigger disk (Proxmox → the LXC → Resources → Root Disk → Resize), or `--min-free-gb <n>` |
| "will switch at the next idle" never happens | `foundry-slot status` says what keeps it busy; a Kilo server with its Studio MCP on the slot holds it: stop that session, or `foundry-slot update --switch-now` when no gate runs |
| "publishes no SHA-256" warning (installers before v0.181.365) | the router's release is older than v0.181.300 and has no `SHA256SUMS`: nothing to fix (the copy came over GitHub's TLS); pin one with `FOUNDRY_SETUP_SHA256=<hex>` if you have it |
| "cannot read v... SHA256SUMS" (stopped) | a release from v0.181.300 on whose `SHA256SUMS` could not be read: try again in a few minutes (the release files appear about half an hour after the tag), pin the hash with `FOUNDRY_SETUP_SHA256=<hex>` (Foundry's own code still needs the signed file from v0.181.365 on), or run unverified with `FOUNDRY_ALLOW_UNVERIFIED=1`. "the code is not used": the same code still works |
| Windows: "publishes no SHA-256 for install/slot.ps1" | the router's release is older than v0.181.356 (the first to publish a sum for `slot.ps1`): a run by hand warns and goes on; the slot's own upgrade (`-Unattended`) stops there: run `install\slot.ps1 -Repair` by hand once |
| Windows: "SHA256SUMS has no line for ..." (stopped) | the release's `SHA256SUMS` was read but does not name that file: by hand, pin the hash with `FOUNDRY_SETUP_SHA256=<hex>` or run unverified with `FOUNDRY_ALLOW_UNVERIFIED=1`; the slot's own upgrade never does either |
| Windows: the upgrade "waits" (rc 12) | the slot's own upgrade could not read the release's `SHA256SUMS` or its signature (`SHA256SUMS.sig`, from v0.181.365 on) yet (its files appear about half an hour after the tag): nothing changed, and with `slot_auto_upgrade` on the coordinator tries again in an hour (no notice to the Lead). After 24 hours of waits for the same release it counts as failed: one notice, Fleet's "upgrade failed" warning, and the 24-hour wait; check that the release's files are published (docs/RELEASE_SIGNING.md, "When the signing fails") |
| "...is not signed by the release key" or "does not verify against its signature" (stopped) | do not go on: the release's `SHA256SUMS` changed after it was signed, or another server answered. Press Fleet → Setup → Releases → **Check sources** and look at the release on GitHub |
| "...is older than v0.181.365, the first..." (stopped) | this installer is newer than the router's release: upgrade the router, or use the installer of the router's own release (RELEASE_SIGNING.md, "Going back") |
| a newer Docker is wanted | `setup-host.sh --upgrade-docker`: only when every slot on the host is idle (a repair never upgrades Docker) |
| "the router refused this slot's key" on a repair | the slot was revoked or deleted: **New code**, then run the installer with it |
| "no workstation ssh key" / "Permission denied (publickey)" | start the coordinator on your main PC (it registers its key), then wait up to 5 minutes or run `foundry-slot-keys` on the slot host |
| "Host key verification failed" | the slot's host key changed without it reporting the new one: run `foundry-slot-keys` on the slot host (or reinstall with a new code) |
| gates never go to the slot | Access → Machines shows "not ready yet": switch it on under Automation → Settings → Studio slots; Foundry also needs `[config_pull]` on (the default) |
