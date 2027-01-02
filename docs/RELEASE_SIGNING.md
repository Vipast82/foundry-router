# Signed releases

Every Foundry-Router release from v0.181.365 on is signed: its `SHA256SUMS` carries a signature
(`SHA256SUMS.sig`), made in GitHub Actions with an SSH key (`ssh-keygen -Y sign`, namespace
`foundry-release`). The installers know the public half of that key. So they know that the file list
came from the release key, not only from whoever controls the download, wherever they download it from
(GitHub, or the LAN copy).

It came in two steps (Victor's choice, plan 17.1 D66):

1. **v0.181.358 (R2a): everything but the key.** The release workflow could sign `SHA256SUMS` and
   `ASSETS.SHA256SUMS` (the Windows installer and the AppImage), and the installers had the check, with
   no key in it. The signed file also names its release and itself (`@release`, `@file` lines), so a
   signed `SHA256SUMS` cannot be passed off as another release's.
2. **v0.181.365 (R2b): the key is pinned** in the installers (workstation.sh and .ps1, slot.ps1,
   setup-host.sh, foundry-slot.sh, git-server.sh and the three create scripts), in the Foundry Client
   (its update and Setup) and in the router (Check sources, the release copy).
3. **v0.181.372: `router.sh` checks it too.** It takes a release only when its `SHA256SUMS` is signed
   by the key, and only the commit that file names (`@commit`): a tag that points to another commit
   stops it before anything is checked out. `FOUNDRY_REPO` (a fork or a test copy, by hand) is taken
   as it is.
4. **v0.181.404: the router's update helper checks it too.** `router-update.sh` has the same key and the
   same check as `router.sh`.

**The key:** `ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIERk8LVDH+fvBkYNt88uG1WJ9ZsQt5TZmqnfEM69L84V`,
fingerprint `SHA256:6GTb/cn34UxK4vUR2AA9KkI7zl3iX7FFm5kNkR5V1eo`. A Claude session generated the pair
on Victor's PC at his request, without displaying the private half. Victor stores the private half as
the GitHub secret himself. No session opens, copies or looks for that file.

## Owner steps: give GitHub the private half

Do this before the tag `v0.181.365` is pushed: from that release on, a release without the secret
publishes no `SHA256SUMS`.

1. Open https://github.com/Vipast82/foundry-router → **Settings** → **Secrets and variables** →
   **Actions** → **New repository secret**.
   - Name: `FOUNDRY_RELEASE_SIGNING_KEY`
   - Secret: the whole contents of the private key file (`foundry-release`, the one WITHOUT `.pub`),
     from the line `-----BEGIN OPENSSH PRIVATE KEY-----` to the line
     `-----END OPENSSH PRIVATE KEY-----`.
   - Click **Add secret**.
2. **Never paste the private key anywhere but that page**: not into a chat, a Claude session, an issue,
   a commit, a config file or the router. Then move the file somewhere offline. Keep that copy: a lost
   key means a repair by hand on every machine (see "Changing the key later").
3. **Sign a release that is already out**, without a new tag: GitHub → **Actions** → the newest
   release's run of "Foundry Client packages" → in the list of jobs, the re-run arrow beside **sums**.
   Only that job runs again. It writes the same `SHA256SUMS` and adds `SHA256SUMS.sig`. GitHub allows
   this for 30 days after the run. Leave **assets** alone for a release before v0.181.365: that job
   signs whatever Windows and Linux files the release page holds at that moment, and nothing needs
   that signature.
   - The job's log must say `signed dist/SHA256SUMS by SHA256:6GTb/cn34UxK4vUR2AA9KkI7zl3iX7FFm5kNkR5V1eo`.
   - If it says "no signing key", the re-run did not see the new secret. Then use **Run workflow** on
     the same page, with the release's **tag** (not a branch) chosen. That builds the Windows and Linux
     installers again and replaces them in that release.
4. **Check**: Fleet → Setup → Releases → **Check sources** checks the release the router runs. A router
   before v0.181.365 says "signed by SHA256:6GTb/... (no key pinned yet)"; from v0.181.365 on it says
   "signed by the release key (SHA256:6GTb/...)".

**Who can sign.** The secret is a repository secret: anyone who can push a tag or a workflow to this
repository can make a signed release. To tighten that, GitHub offers an **environment** (Settings →
Environments) that holds the secret and asks you to approve each release, and a **tag ruleset** (Settings →
Rules) for who may push `v*` tags. Neither is set up, and the workflow names no environment today: ask a
session for that change first.

## The tests come first

From v0.181.368 on, the **tests** job runs the whole test suite on Linux, on the tag's own commit, before
anything is signed. **sums** and **assets** wait for it. So `SHA256SUMS` appears about half an hour after
the tag, and a release whose tests fail is never signed: no installer or Foundry Client takes it. Read the
job's log. A real fault needs a new release. A test that failed by chance: **Re-run failed jobs** runs the
tests again, then the jobs that wait for them.

## When the signing fails

From v0.181.365 on, the release job stops when the secret is missing, when the key does not load, when
it is not a key this release pins, or when the signing itself fails. `SHA256SUMS` is then not published,
so no installer or Foundry Client of v0.181.365 or later installs that release. They wait or stop, and
change nothing. (A Foundry Client of v0.181.363 or older knows no key: it still updates to it.) The log of
the **sums** (or **assets**) job says why, and GitHub marks the run as failed. Check sources on the router
says the release has no `SHA256SUMS`, with an alert.

The **assets** job also stops when the release page's Windows or Linux file is not the one that run
built. Then look at the release page: someone or another run replaced a file.

Fix the secret, then open the failed run and choose **Re-run failed jobs**. The tag stays as it is. If
the log still says "no signing key", use **Run workflow** with the release's tag.

## What is accepted when

- Releases before v0.181.365 install exactly as before with their own installers, signed or not. Unsigned
  releases are never locked out by a date.
- An enrolment code works once. So workstation.sh, workstation.ps1, slot.ps1 and setup-host.sh check the
  signature of the router's release before they use the code. After a stop there, the same code still works.
- From v0.181.365 on (`SIGS_FROM`), a release must be signed by the pinned key:
  - a signature that does not verify always stops the installer, nothing changed;
  - a missing or unreadable signature stops it too; a run by hand can go on with
    `FOUNDRY_ALLOW_UNVERIFIED=1` (a loud warning; a signature that is there is still checked); a
    Windows slot's own upgrade never does (an
    unreadable signature waits and tries again an hour later, like an unreadable `SHA256SUMS`);
  - an installer that finds no `ssh-keygen` with `-Y verify` (Windows OpenSSH before 8.1; on Windows
    the installers look in System32\OpenSSH, then Git for Windows, never first on PATH) stops and
    says so;
  - a signed `SHA256SUMS` whose `@release` or `@file` line does not name the release and file asked
    for stops it like a bad signature;
  - the Foundry Client's update and Setup also need the signed `@commit` line to be the tag's commit. An
    update that cannot read the signature yet is tried again after 6 hours, and is an alert after a day.
- A fork: its releases are not signed by this key. The Foundry Client cannot update from a fork named in
  `client.update_repo`, and Setup cannot install from one. The installers run by hand with
  `FOUNDRY_REPO` or `-Repo` take that repository as it is, without this check, as before.
- The LAN copy alone (GitHub does not answer) counts only with a valid signature.
  `FOUNDRY_ALLOW_UNVERIFIED=1` does not change that.
- A newer installer (with the key pinned) asked to install a release before `SIGS_FROM` treats it as
  unsigned: it stops, and a run by hand can go on with `FOUNDRY_ALLOW_UNVERIFIED=1`. That release's
  own installer, downloaded by hand from that release, installs it as before (it pins no key). The
  Foundry Client's update and Setup stop there too, with no way past it: update the router first.
- `FOUNDRY_SETUP_SHA256=<hex>` still pins the installer copy by hand.

## Going back to a release before v0.181.365

No machine goes back over this check by itself, and none is locked in. Go in this order. v0.181.363 is
the example; any older release works the same way.

1. **The router first**, as INSTALL_ROUTER.md, "Rolling back":
   `FOUNDRY_ALLOW_UNVERIFIED=1 bash /opt/foundry-router/app/install/router.sh --upgrade --version 0.181.363`.
   The `router.sh` of v0.181.372 or later stops at a release before v0.181.365 without the variable
   (that release is not signed); an older `router.sh` checks no signature.
2. **The workstation.** An update that fails puts the old release back by itself, also from v0.181.365 to
   v0.181.363. That moves the checkout, installs that release's requirements and puts back the database
   if the update had changed it. It reads no signature. To go back later, first turn
   `client.auto_update` off (an older client would take v0.181.365 again at its next check), then follow
   CLIENT_MANAGER.md, "Rolling back an update". **Update now** and Setup of v0.181.365 refuse an older
   release. (For the release installed just before, and from v0.181.372 on, the Updates card has a button:
   CLIENT_MANAGER.md, "Back to the previous release".)
3. **A Linux slot.** Its Foundry code follows the workstation before the next gate: nothing to do. Its
   image can stay: v0.181.365 changes nothing in it. To build the older image too, on the slot:
   `FOUNDRY_ALLOW_UNVERIFIED=1 foundry-slot update --version 0.181.363`. Without the variable, the
   `foundry-slot` of v0.181.365 stops, and the slot keeps its image. (An older `foundry-slot` checks no
   signature and builds it either way.)
4. **A Windows slot.** Download the older release's own `slot.ps1` and run it with `-Repair`, as in
   WINDOWS_SLOT_RUNBOOK.md, "After a Foundry release", with `<release>` = 0.181.363. It pins no key, so it
   asks for no signature. The slot's own upgrade never goes back.
5. **The LAN git server** can stay: its `git-server.sh` keeps its newer copy and says so at `update`.

To install or repair any machine while the router runs an older release, use that release's own installer.
A newer installer stops there with "older than v0.181.365, the first ...", before it uses
the code. Run by hand with `FOUNDRY_ALLOW_UNVERIFIED=1` it goes on.

**A Linux slot host checks signatures only once its `foundry-slot` is v0.181.365's.** An image update does
not replace `/usr/local/bin/foundry-slot`: only `setup-host.sh` does. So run `setup-host.sh --repair` once
on each Linux slot host after the router runs v0.181.365. Until then its image updates work as before,
with no signature check, and Fleet does not say so.

**Forward again** needs no step of its own: **Update now**, the slot's own upgrade, or the installer. A
release before v0.181.365 pins no key, so its client and its `foundry-slot` take v0.181.365 as they took
every release before. Where an older installer hands over to v0.181.365's (a new machine, a repair, a
Windows slot's upgrade), that one needs the release's signature, and `ssh-keygen` from OpenSSH 8.1 or newer.

## Changing the key later

The check on a machine is done by the installer already there (a slot's `slot.ps1`, the git server's
own `git-server.sh`), with the key list of ITS release. So a new key must be known to the machines
before releases are signed with it:

1. Make the new key on your own PC, in a folder that is not synced or shared, and paste its public line
   (the one line of the `.pub` file) to a session. Leave the secret as it is.

   ```
   ssh-keygen -t ed25519 -C foundry-release -f foundry-release-2
   ```

   When it asks for a passphrase, press Enter twice: GitHub Actions has to use the key without anyone
   typing. Do not give the empty passphrase on the command line: in PowerShell 7, `-N '""'` sets a
   passphrase of two quote marks. Check that there is none, in PowerShell 7.3 or newer or in Git Bash
   (Windows PowerShell 5.1 drops the empty `""` and then reports an error). It must print nothing and no
   error; the output is thrown away:

   ```
   ssh-keygen -y -P "" -f foundry-release-2 > $null
   ```
2. The session ships a release that pins BOTH keys; it is still signed with the old key. Let every
   machine upgrade to it (a Windows slot does it itself when its project has `slot_auto_upgrade` on, else run its
   `install\slot.ps1 -Repair`; run the other installers' `--repair` or upgrade).
3. Then replace the secret with the new private key. Releases from then on are signed with
   the new key, and the machines accept it. (The release job refuses a key its release does not pin, so
   swapping the secret too early fails the release, not the machines.)
4. A later release drops the old key.

If the key in the secret is lost (the secret deleted, no copy) or leaked, there is no smooth path:
machines that pin only that key refuse releases signed by a new one ("does not verify", never
bypassed). After making a new key and a release that pins it, each machine needs one repair by hand
with that release's installer, downloaded and checked by hand against its `SHA256SUMS`
(`Get-FileHash` / `sha256sum`, docs/INSTALL_SLOTS.md); a slot's own upgrade stops until then, and the
git server keeps its current copy. A leaked key also lets someone sign a fake release until the
machines no longer pin it: replace it at once.

## Files

- `.github/workflows/client-release.yml`: the `sums` and `assets` jobs.
- `packaging/sign-sums.sh`: signs one file with the key from the secret, only when this release pins that
  key; prints the key's fingerprint.
- `foundry_platform/sshsig.py`: the Python check (the router's Check sources and release copy, the Foundry Client's update and Setup).
- The installers' `RELEASE_SIGNERS` / `$ReleaseSigners` and `SIGS_FROM` / `$SigsFrom` constants
  (foundry-slot.sh too, from v0.181.363; router-update.sh from v0.181.404).
- `install/release-fetch.py`: reads a release from GitHub and the LAN copy and checks it; the same text
  is in each installer.
