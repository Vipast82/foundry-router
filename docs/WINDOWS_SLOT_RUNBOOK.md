# Windows slot runbook: from a bare PC to a pilot gate (v0.181.349)

> **Do not enrol a Windows slot yet (v0.181.350).** An audit found that the lanes account can read
> the slot key and so report another administrator as the lanes account: lane work would then run
> elevated. Wait for the release that fixes it (the router and coordinator check the lanes account
> themselves, and the lanes account no longer reads anything that speaks for the slot). A Linux
> slot is not affected.

This is the owner's list, in order, for turning a Windows PC into a Studio slot. The reasons and
the details are in [INSTALL_SLOTS.md](INSTALL_SLOTS.md#a-windows-slot-draft). `install\slot.ps1`
is still a DRAFT: nothing here has run on a real Windows slot yet. This runbook is the pilot.

Not yet: moving a Windows slot to another user. The router refuses it until D62 (a fresh
profile for the Studio and lanes accounts on each change of user) is built. Assign to between
projects of the same owner works.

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
   logs in to it over ssh for upkeep only. It is the **ssh user** on Access -> Machines.
2. **The Studio account.** A standard account (not an administrator). It runs Studio and holds
   the owner's Roblox sign-in. The installer takes it as `-StudioUser`.
3. **The lanes account.** A standard account, not the Studio account. It runs the lanes, Rojo
   and the gate's checkout and pipeline. The installer takes it as `-LanesUser`.

Sign in to each account once, so Windows makes its profile. The installer refuses an account
that has never signed in.

## 3. The Studio account

- Turn Remote Desktop on: Settings -> System -> Remote Desktop.
- Keep Network Level Authentication on (Remote Desktop -> "Require devices to use Network Level
  Authentication to connect"). It asks for the account's password before Windows shows a
  desktop.
- Never forward port 3389 beyond the LAN (no port forward on the internet router). From outside
  the LAN, use a VPN into it.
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

- Signed in as it: install [Rokit](https://github.com/rojo-rbx/rokit). The gate's first
  checkout runs `rokit install` and `wally install` as this account.
- Give it nothing else. It needs no administrator rights and no Remote Desktop.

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
   This is `install\slot.ps1` from the router's release. An https router also needs
   `-Fingerprint <SHA-256>`. Give the code when it asks.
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

## 7. Smoke checklist

Run `foundry-slot` as the admin account: in Git Bash run as administrator on the slot, as
`C:/Foundry/bin/foundry-slot <verb>`. Tick each line before the pilot gate counts.

1. **status**: `foundry-slot status` names the project, `studio: running since ..., version
   ...` and `scripts: v<release>`. Access -> Fleet shows the same Studio version and scripts.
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

Also check by hand once: `ssh <lanes account>@<slot>` with Foundry's key logs in as the lanes
account, and the lanes account cannot make a hard link in `C:\Foundry\secrets` to a file it
cannot write.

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
