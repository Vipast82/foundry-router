# Signed releases

From v0.181.358 every Foundry-Router release can carry a signature over its `SHA256SUMS`
(`SHA256SUMS.sig`), made in GitHub Actions with an SSH key (`ssh-keygen -Y sign`, namespace
`foundry-release`). The installers then know that the file list came from the release key, not only
from whoever controls the download, wherever they download it from (GitHub now, a LAN copy later).

This happens in two steps (Victor's choice, plan 17.1 D66):

1. **v0.181.358 (R2a): everything but the key.** The release workflow signs `SHA256SUMS` and the new
   `ASSETS.SHA256SUMS` (the Windows installer and the AppImage) when the secret
   `FOUNDRY_RELEASE_SIGNING_KEY` exists, and publishes no signature while it does not. The
   installers that read `SHA256SUMS` (workstation.sh and .ps1, slot.ps1, setup-host.sh, git-server.sh
   and the three create scripts) have the code that checks the signature, but no key is pinned in
   it, so nothing is checked and nothing changes. (The Foundry Client's update and Setup wizard have
   the check since v0.181.361, with no key pinned either. The block that reads Foundry's code from GitHub
   and the LAN copy has it too since v0.181.363, so foundry-slot.sh is one more place to pin the key.
   router.sh does not check signatures.) The signed file also names its release
   and itself (`@release`, `@file` lines), so a signed `SHA256SUMS` cannot be passed off as another
   release's. Fleet → Setup → Releases → Check sources shows whether a release is
   signed and by which key.
2. **R2b (the release after you hand over the public key): the key is pinned.** The public key goes
   into every installer and into the router. From R2b's own release on, a release's `SHA256SUMS` must
   carry a valid signature by that key, or the installers stop.

No Claude session makes, reads or stores the private key.

## Owner steps: make the key and give GitHub the private half

Do these once, on your own PC, after v0.181.358 is released.

1. Open PowerShell or Git Bash in a folder of your own (not a synced or shared folder) and run:

   ```
   ssh-keygen -t ed25519 -C foundry-release -f foundry-release
   ```

   When it asks for a passphrase, press Enter twice. The key must have no passphrase: GitHub Actions
   has to use it without anyone typing. It makes two files: `foundry-release` (the private key) and
   `foundry-release.pub` (the public key).

2. Open https://github.com/Vipast82/foundry-router → **Settings** → **Secrets and variables** →
   **Actions** → **New repository secret**.
   - Name: `FOUNDRY_RELEASE_SIGNING_KEY`
   - Secret: the whole contents of the file `foundry-release`, from the line
     `-----BEGIN OPENSSH PRIVATE KEY-----` to the line `-----END OPENSSH PRIVATE KEY-----`.
   - Click **Add secret**.

3. Paste **only** the one line of `foundry-release.pub` to a Claude session. It starts with
   `ssh-ed25519`. The public key is not secret; the session pins it in R2b.

4. **Warning: never paste the private key anywhere but the GitHub secret page.** The private key is
   the file `foundry-release`, the one WITHOUT `.pub`. Do not paste it into a chat, a Claude session,
   an issue, a commit, a config file or the router. After step 2, move it somewhere offline or delete
   it: the copy in the GitHub secret is the one that signs (see "Changing the key later" for what a
   lost or leaked key means).

5. **Check** after the next release (the first tag pushed after step 2):
   - the release workflow's **sums** job log has a line `signed dist/SHA256SUMS by SHA256:...`;
   - once the router runs that release (or a later one), Fleet → Setup → Releases → **Check sources**
     shows "signed by SHA256:... (no key pinned yet)" (it checks the router's own release);
   - that `SHA256:...` equals the second field of `ssh-keygen -lf foundry-release.pub` on your PC.
   - If the sums job shows an error such as "the signing key does not load" (a passphrase was set, or
     the `.pub` file was pasted), the release is still published with its `SHA256SUMS` but without a
     signature: fix the secret (step 2 again with the right file) and push the next release.

## What is accepted when

- Releases before R2b's release install exactly as before with their own installers, signed or not. Unsigned releases are
  never locked out by a date.
- From R2b's release on (`SIGS_FROM`), a release must be signed by the pinned key:
  - a signature that does not verify always stops the installer, nothing changed;
  - a missing or unreadable signature stops it too; a run by hand can go on with
    `FOUNDRY_ALLOW_UNVERIFIED=1` (a loud warning); a Windows slot's own upgrade never does (an
    unreadable signature waits and tries again an hour later, like an unreadable `SHA256SUMS`);
  - an installer that finds no `ssh-keygen` with `-Y verify` (Windows OpenSSH before 8.1; on Windows
    the installers look in System32\OpenSSH, then Git for Windows, never first on PATH) stops and
    says so;
  - a signed `SHA256SUMS` whose `@release` or `@file` line does not name the release and file asked
    for stops it like a bad signature.
- A newer installer (with the key pinned) asked to install a release before `SIGS_FROM` treats it as
  unsigned: it stops, and a run by hand can go on with `FOUNDRY_ALLOW_UNVERIFIED=1`. That release's
  own installer, downloaded by hand from that release, installs it as before (it pins no key).
- `FOUNDRY_SETUP_SHA256=<hex>` still pins the installer copy by hand.

## Changing the key later

The check on a machine is done by the installer already there (a slot's `slot.ps1`, the git server's
own `git-server.sh`), with the key list of ITS release. So a new key must be known to the machines
before releases are signed with it:

1. Make the new key (step 1, another file name) and paste its public line to a session. Leave the
   secret as it is.
2. The session ships a release that pins BOTH keys; it is still signed with the old key. Let every
   machine upgrade to it (a Windows slot does it itself when its project has `slot_auto_upgrade` on, else run its
   `install\slot.ps1 -Repair`; run the other installers' `--repair` or upgrade).
3. Then replace the secret with the new private key (step 2). Releases from then on are signed with
   the new key, and the machines accept it.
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
- `packaging/sign-sums.sh`: signs one file with the key from the secret; prints the key's fingerprint.
- `foundry_platform/sshsig.py`: the Python check (the router's Check sources and release copy, the Foundry Client's update and Setup).
- The installers' `RELEASE_SIGNERS` / `$ReleaseSigners` and `SIGS_FROM` / `$SigsFrom` constants
  (foundry-slot.sh too, from v0.181.363).
- `install/release-fetch.py`: reads a release from GitHub and the LAN copy and checks it; the same text
  is in each installer.
