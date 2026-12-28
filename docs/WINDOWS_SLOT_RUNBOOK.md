# Windows slot runbook: from a bare PC to a pilot gate (v0.181.351)

> **Do not enrol a Windows slot yet (v0.181.351).** An audit found that the lanes account could read
> the slot key and so report another administrator as the lanes account: lane work would then run
> elevated. v0.181.351 carries the fixes (the coordinator checks the lanes account itself, and the
> lanes account no longer reads anything that speaks for the slot). Wait until that release has
> been reviewed and this note is lifted. A Linux slot is not affected.

This is the owner's list, in order, for turning a Windows PC into a Studio slot. The reasons and
the details are in [INSTALL_SLOTS.md](INSTALL_SLOTS.md#a-windows-slot-draft). `install\slot.ps1`
is still a DRAFT: nothing here has run on a real Windows slot yet. This runbook is the pilot.

Moving a Windows slot to another user (v0.181.354, D62): Assign to does it once the slot's scripts
and the new project's coordinators are v0.181.354 or newer; both accounts then get fresh profiles
and the slot a new key (INSTALL_SLOTS.md, "A Windows slot given to another user"). After such a move
the new owner installs Roblox Studio in the Studio account, then signs in. Run the pilot checks there
after the first move.

## 1. The PC

- Windows 11 Pro (Home cannot be reached by Remote Desktop). Use the PC only as a slot.
- The installer checks it against the router's recommended specs (Fleet -> Setup) before it
  changes anything past the enrolment (it only locks `C:\Foundry` to administrators first).
  Below a minimum a new slot stops and names the LOW lines. `-InstallAnyway` goes on all the
  same. A slot already in service only gets a warning. See section 8 for a red check later.
- Keep Windows Update on, but plan its restarts: a restart ends Studio (see auto-logon below).

## 2. The three accounts

The slot needs three local accounts. Make them as an administrator, for example
`net user <name> * /add` (it asks for the password).

1. **The admin account.** An administrator. You run the installer as it, and the coordinator
   logs in to it over ssh for upkeep only. It is the **ssh user** on Access -> Machines. The
   installer stops before it touches sshd when it runs as another account, naming both: sshd lets
   only the account running the installer (and the lanes account) log in, so the coordinator
   would be locked out. Run it as the ssh user, or have an admin change the slot's ssh user on
   Access -> Machines. A router older than v0.181.351 does not name the ssh user, and the
   installer stops too.
2. **The Studio account.** A standard account (not an administrator). It runs Studio and holds
   the owner's Roblox sign-in. The installer takes it as `-StudioUser`.
3. **The lanes account.** A standard account, not the Studio account. It runs the lanes, Rojo
   and the gate's checkout and pipeline. The installer takes it as `-LanesUser`.

Sign in to each account once, so Windows makes its profile. The installer refuses an account
that has never signed in.

The Studio and lanes accounts must be **standard** accounts. The installer checks each with
`account-check.ps1`: an account in Administrators, Power Users, Backup Operators, Hyper-V
Administrators, Storage Replica Administrators (or another privileged group) is refused, and so
is a disabled one. So is an account that holds a right as strong as an administrator's (for
example SeImpersonate, SeBackup, SeRestore, SeDebug or SeTakeOwnership), itself or through a
group it is in: take that right away in Local Security Policy (User Rights Assignment). A
privileged group that holds another group (for example Domain Admins on a PC joined to a domain,
or Everyone) also stops it, naming the group: membership through it cannot be ruled out.

**Use a local PC.** On a PC joined to Microsoft Entra ID or to a domain, Administrators holds
groups (Entra roles, Domain Admins). A deleted account can also leave its SID in Administrators
(an orphaned SID, shown as `S-1-5-21-...`). Each of these reads as `unknown`. The installer then
refuses the account, and later the coordinator gives the slot no lane work. Use a PC that is not
joined to Entra ID or a domain, and remove orphaned SIDs from Administrators.

**ssh after the install.** Only the admin account and the lanes account log in over ssh, and only
with Foundry's keys: there is no password ssh at all, for any account. The Studio account can no
longer ssh. The installer writes this at the top of `C:\ProgramData\ssh\sshd_config`
(`AllowUsers`, `PasswordAuthentication no`, `ChallengeResponseAuthentication no`). If you keep an
`AllowUsers` line of your own there, remove it first: the installer stops when sshd would allow
another account. On every run it asks sshd what it will use for the admin and the lanes account
(`sshd -T -C user=<account>,...`). A `Match` block of your own that turns password or
keyboard-interactive login back on for either stops the run, and so does `sshd -T` failing.

## 3. The Studio account

- Turn Remote Desktop on: Settings -> System -> Remote Desktop.
- Keep Network Level Authentication on (Remote Desktop -> "Require devices to use Network Level
  Authentication to connect"). It asks for the account's password before Windows shows a
  desktop.
- Never forward port 3389 beyond the LAN (no port forward on the internet router). From outside
  the LAN, use a VPN into it.
- The Studio account never logs in over ssh (the installer allows only the admin and the lanes
  account). Remote Desktop is its only way in.
- Put the Studio account in Remote Desktop Users:
  `net localgroup "Remote Desktop Users" <studio account> /add`.
  The owner signs in to it by Remote Desktop.
- Signed in as it: install Roblox Studio and sign in to Roblox with the owner's account.
- Name the slot's TEST place so its window title starts with `[SLOT-`.
- Close the Remote Desktop window to leave. Do not sign out: signing out ends Studio.

**Auto-logon (optional).** Without it, after a restart nothing runs Studio until someone signs
in to the Studio account by Remote Desktop. With auto-logon (for example Sysinternals Autologon)
Windows signs the Studio account in at boot. The risks:

- Anyone at the PC's screen and keyboard gets that desktop, signed in to the owner's Roblox
  account.
- The account's password is stored on the PC, and an administrator can read it.
- A Foundry reset of the Studio account (D61, when a move to another user is allowed) sets a new
  password. Auto-logon then fails until you set it again.

Use it only on a PC in a room you control.

## 4. The lanes account

- Sign in to it once (Windows makes its profile). You no longer install Rokit in it
  (v0.181.353, D62): the installer puts a pinned `rokit.exe` in `C:\Foundry\tools`, and this
  account's Rokit home is `C:\Foundry\studio-slot\rokit`. The gate's first checkout runs
  `rokit install` and `wally install` as this account there.
- Give it nothing else. It needs no administrator rights and no Remote Desktop. It must not be
  in any privileged group (Administrators, Power Users, Backup Operators): the installer refuses
  it, and the coordinator gives the slot no lane work while the slot reports it as one.
- It gets its own key, which only pulls the slot's secrets (`C:\Foundry\studio-slot\lanes-key.txt`).
  It cannot read the slot key.
- `C:\Foundry\lanes`, `studio-slot\work`, `studio-slot\state` and `studio-slot\relay` each hold a
  file `.foundry-keep`. Leave it there: it keeps the folder from ever being empty, so the account
  cannot turn the folder into a junction. Neither the lanes account nor the Studio account can
  remove it.

## 5. The PC's settings

- **Developer Mode off.** Settings -> System -> For developers -> Developer Mode: Off. With it
  on, a standard account may make file symbolic links, and the lanes account could plant one.
- **Git 2.46 or newer.** The installer installs Git with winget. If an older Git is already
  there, run `winget upgrade --id Git.Git` first. Check with `git --version`.
- **Execution policy.** Run `Get-ExecutionPolicy -List` in PowerShell. The MachinePolicy and
  UserPolicy rows must say Undefined. A Group Policy there wins over `-ExecutionPolicy Bypass`
  and stops the installer and the reset script. If Windows marked the file as downloaded, run
  `Unblock-File slot.ps1` too.
- **Defender exclusions (optional, your choice).** Git, wally and Rokit run faster when Defender
  does not scan the lane stores and the game copies. If you want that, exclude only these two:
  `Add-MpPreference -ExclusionPath "C:\Foundry\lanes","C:\Foundry\studio-slot\work"`.
  The cost: Defender no longer scans what the gate's tools and the agents write there. Never
  exclude all of `C:\Foundry`, and never `app`, `venv`, `bin` or `npm`.

## 6. Add the slot and run the installer

1. On the router: Access -> Machines -> **Add a Studio slot**, system **Windows**, ssh user = the
   admin account. Keep the one-time code.
2. On the PC, as the admin account, in PowerShell run as administrator:

   ```powershell
   cd $env:TEMP
   Invoke-WebRequest -UseBasicParsing https://raw.githubusercontent.com/Vipast82/foundry-router/v<release>/install/slot.ps1 -OutFile slot.ps1
   powershell -ExecutionPolicy Bypass -File .\slot.ps1 -Router http://<router>:11435 -StudioUser <studio account> -LanesUser <lanes account>
   ```

   `cd $env:TEMP` first: the admin account's own temp folder, where no other account writes.
   This is `install\slot.ps1` from the router's release. From v0.181.356 on you can check it
   before running it: `(Get-FileHash .\slot.ps1).Hash` must equal the `install/slot.ps1` line of
   `https://github.com/Vipast82/foundry-router/releases/download/v<release>/SHA256SUMS`. The
   installer checks the router's copy of itself the same way before it runs it. An https router also needs
   `-Fingerprint <SHA-256>`. Give the code when it asks.
   On an http router (allowed, D63) a peer on your LAN can fake the answer of the slot's key
   task and get admin ssh on the slot, and the slot key travels unencrypted. An https router
   with a pinned fingerprint closes both.
3. If the spec check stops it, read its LOW lines. Fix the PC, or, to go on all the same, run it
   again with the same options plus `-Repair -InstallAnyway` (give `-StudioUser` again: the
   installer does not keep it). The same holds when it says the spec check did not run. The
   slot keeps its enrolment, so no new code is needed.
   If it stops because `C:\Foundry` holds items another account made, check the items it names.
   Then remove `C:\Foundry` (or move it aside) and run it again. That removes the enrolment too,
   so make a new code first.
4. On Access -> Machines: press **Lanes: on** for the slot and set its place.
5. Sign in to the Studio account by Remote Desktop once, so its Foundry Client writes its relay
   file. Close the window (do not sign out).
6. Run the installer again as the admin account:
   `powershell -ExecutionPolicy Bypass -File .\slot.ps1 -Repair -StudioUser <studio account>`.
   It then tells the router that Studio gates run here. Always give `-StudioUser` again: a run
   without it turns the Studio gate off. The router address and the lanes account are kept.
7. Check the slot's Settings on Access -> Machines: **Lanes account** names the lanes account and
   **Studio gates run here** is on.
8. If the installer says writing an account's client settings did not run, give that account
   "Log on as a batch job" (Local Security Policy) and run it again.
9. To change the lanes account later: an admin changes it on Access -> Machines first (the
   slot's Settings), then run the installer with `-LanesUser <new account>`. The router refuses
   a different lanes account from the installer alone. The installer reads the router's lanes
   account right after the enrolment and stops there, before ssh or any folder changes.
10. A slot an admin switched off stays off when the installer runs again: the installer says so,
    and an admin switches it on again on the router.
11. **A slot upgraded from v0.181.347 to .350.** Those releases let the lanes account read the
    slot key. The installer removes that grant and, at its end, says: "make a new code on Access
    -> Machines and run this again: the old slot key was readable by the lanes account". Do that:
    a new code gives the slot a new key, and the router revokes the old one.
12. The installer stops when a folder another account writes in holds a file with more than one
    name (a hard link), naming it. Its permissions are never changed: they would change the file
    behind its other names too. Remove that name, then run the installer again.
13. After Windows is reinstalled on the PC, its ssh host keys are new and wait for an admin. On
    the slot, run `ssh-keygen -lf C:\ProgramData\ssh\ssh_host_ed25519_key.pub` (and the same for
    the other `ssh_host_*_key.pub` files). Compare the fingerprints with the pending ones on Access
    -> Machines -> the slot's Settings, then accept them there. Until then the coordinator keeps
    using the old keys, so it cannot reach the slot.

## 7. Smoke checklist

Run `foundry-slot` as the admin account: in Git Bash run as administrator on the slot, as
`C:/Foundry/bin/foundry-slot <verb>`. Tick each line before the pilot gate counts.

1. **status**: `foundry-slot status` names the project, `lanes-account: <lanes account>
   standard`, `studio: running since ..., version ...` and `scripts: v<release>`. Access -> Fleet
   shows the same Studio version and scripts. A lanes account that is not `standard` gets no
   lane work.
2. **doctor**: `foundry-slot doctor --project <id> --place-id <n>` prints only ok lines. The
   relay line comes first; a FAIL there is a slot problem, not a sign-in.
3. **spec-check**: `foundry-slot spec-check` prints no LOW line and writes
   `C:\Foundry\specs-result.json`. Each hour the coordinator runs the same check itself on the
   slot when it is idle, and Fleet shows that result.
4. **A lane**: let slot fill give the slot a lane sprint (one that needs neither Studio nor
   Blender). Its session runs as the lanes account and its commits come back.
5. **A Studio gate**: bind a track to the slot (`tracks create --slot <slot>`) and run a sprint
   that needs Studio. `slot-checkout` runs as the lanes account, Studio reopens on the place,
   and the gate passes.
6. **An mcp_push gate**: for a game with `studio_sync = "mcp_push"`, a gate stops Rojo and the
   push runs as the lanes account (`foundry-slot push-check`). The gate passes.
7. **A reseed within one owner**: Assign to another project of the same owner. The slot pool
   reseeds the slot, and the next checkout points Rojo at the new game and reopens Studio.
8. **The account check**: `foundry-slot doctor --roblox-user <owner's Roblox user id>
   --account-only` prints `ok account`. The coordinator runs the same check every hour. Do not
   test it by signing Studio in to another Roblox account: the check may then reset the Studio
   account's password (D61).

Also check by hand once:

- `ssh <lanes account>@<slot>` with Foundry's key logs in as the lanes account.
- A lane session's Studio tools (v0.181.352, D64): its Kilo lists only the lanes' Studio MCP
  tools (`execute_luau`, the playtest, runtime-eval, log, screenshot, device and state tools),
  a call to any other Studio tool comes back "not allowed on this slot", and `foundry-slot
  status` then prints `relay-tools: limited, <n> refused (last: <tool>)`.
- The accepted risk (v0.181.354): `execute_luau` stays open to the lanes account, so the AI's
  code acts in Studio with the owner's Roblox sign-in, as a plugin would (INSTALL_SLOTS.md,
  "Accepted risk: what `execute_luau` can do"). Keep the slot's place a TEST place and Studio
  access to API services off unless a test needs it.
- `ssh <studio account>@<slot>` is refused, even with a key in that account's own `~\.ssh`.
- `ssh -o PubkeyAuthentication=no <admin account>@<slot>` is refused (no password ssh).
- The inbox OpenSSH's version: in PowerShell run as administrator,
  `& "$env:SystemRoot\System32\OpenSSH\sshd.exe" -V` (an older build prints it in its usage
  text). Note it in the pilot report. The installer writes `ChallengeResponseAuthentication no`,
  which every release reads (`KbdInteractiveAuthentication` is unknown before OpenSSH 8.7).
- Signed in as the lanes account: it cannot read `C:\Foundry\studio-slot\slot-key.txt`, cannot
  rename or remove `C:\Foundry\lanes`, `studio-slot\work` or `studio-slot\state` nor the
  `.foundry-keep` file in each, and cannot make a hard link in `C:\Foundry\secrets` to a file it
  cannot write. It can still make, change and remove its own files and folders below them (a
  game copy in `work`, a lane in `lanes`, a mark in `state`).
- Signed in as the Studio account: it cannot rename or remove `C:\Foundry\studio-slot\relay` nor
  its `.foundry-keep`.

When every line passes, the pilot gate is done. Lifting the installer's DRAFT note is an owner
step after the pilot.

## 8. After a Foundry release

Most releases leave a Windows slot alone. Its scripts are **behind** only when they are older
than the last release that changed them. Access -> Fleet and the board then say so on the
slot's row.

1. Wait until the slot is idle: no gate and no lane session on it. In Git Bash run as
   administrator, `C:/Foundry/bin/foundry-slot idle` exits 0 when it is.
2. Sign in as the slot's admin account. In PowerShell run as administrator:

   ```powershell
   cd $env:TEMP
   Invoke-WebRequest -UseBasicParsing https://raw.githubusercontent.com/Vipast82/foundry-router/v<release>/install/slot.ps1 -OutFile slot.ps1
   powershell -ExecutionPolicy Bypass -File .\slot.ps1 -Repair -StudioUser <studio account>
   ```

   `<release>` is the router's release. Give `-StudioUser` again (without it the Studio gate is
   turned off). If the slot became busy, the installer stops before it moves Foundry: run it
   again when the slot is idle.
3. Check Fleet: the slot's scripts line shows the new release and the behind note is gone.

**The slot can do this itself (v0.181.355).** A slot whose scripts are at v0.181.355 or newer can
run this repair on its own, when its project's `slot_auto_upgrade` setting is on (Project
settings; off by default). The coordinator starts it when the slot is idle, and Fleet shows
"upgrading", then "upgraded" or "upgrade failed". After a failure, run the steps above by hand and
read `C:\Foundry\studio-slot\upgrade.log`. A slot older than v0.181.355 needs the steps above
by hand once, with a `slot.ps1` of v0.181.356 or later checked against its release's
`SHA256SUMS` (INSTALL_SLOTS.md, "Check the `slot.ps1` you download by hand": the
`Get-FileHash` line must print `True`). INSTALL_SLOTS.md ("A Windows slot upgrades itself") has the details.

**A red spec check.** The installer checks the PC again on every run. On a slot already in
service a result below the minimum is only a warning, and the run goes on. Then:

- Read the LOW lines (the installer prints them; Fleet shows the hourly result).
- Compare them with the recommended specs on Fleet -> Setup.
- Fix what you can: free disk space, add RAM, give a VM more cores.
- The coordinator runs `foundry-slot spec-check` itself on the slot each hour when it is idle,
  so Fleet shows the new result within the hour. You need not check again by hand. To see it
  at once, run it yourself in Git Bash run as administrator:
  `C:/Foundry/bin/foundry-slot spec-check`.
- If it cannot be fixed, take the slot's work elsewhere (Lanes: off for it on Access -> Machines)
  until it can.
