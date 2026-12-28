# Installing the LAN git server (Forgejo): one code, one command

Since v0.181.332 (repos and mirrors since v0.181.333). The **git server** is Forgejo in its own
small LXC on your LAN, one for every user, for game repos that should not live on GitHub. You
add it in the router, run one installer, and the router keeps the Forgejo admin's API token.
Nothing runs until an admin adds a server. Source: the Roblox game factory plan, 12.2 and 12.3
(D32-D37, D47, D53).

Code: `install/create-git-lxc.sh`, `install/git-server.sh`, `foundry_router/git_servers.py`
(enrolment, status, alerts) and `foundry_router/git_repos.py` (repos, deploy keys, mirrors).

## Before you start

- **The release is pushed.** Both installers download `git-server.sh` from the GitHub tag of the
  router's version (`raw.githubusercontent.com/.../v<router version>/install/`) and check it
  against that release's `SHA256SUMS`. A release that is deployed but not pushed (or whose release
  files are not up yet) cannot be installed: push it first, then wait about half an hour.
- **The router has HTTPS:** its HTTPS listener is on (Access → Secrets → Transport), or you use its DNS
  name through a trusted reverse proxy. The git server enrols over HTTPS only, and the router takes the
  admin token only over HTTPS.
- **The secret store is unlocked** (Access → Secrets). With it locked the enrolment is refused,
  and the code still works.
- **Optional: a NAS folder for the nightly backups**, mounted in the LXC. It can be set later.

## 1. Add it in the router: Access → Git servers → Add a git server

| Field | What to enter |
|---|---|
| Name | e.g. `git-lan`: lower-case letters, digits and `-`, starting with a letter, up to 31 characters |
| Note | anything, e.g. `Proxmox LXC 210` |

**Add and make a code** shows a one-time **enrollment code** and the commands for your release.
The code works once, until it expires (Access → Machines' code lifetime, 30 minutes by default).
Ten wrong codes from one address in 10 minutes are refused. **New code (install again)** on the
server's card makes another.

## 2. Run the installer

*Easiest: the Proxmox host makes the LXC too.* In Proxmox: Datacenter → your node → **Shell**,
as root:

    curl -fsSLO https://raw.githubusercontent.com/Vipast82/foundry-router/v<release>/install/create-git-lxc.sh
    bash create-git-lxc.sh

It asks the following; Enter accepts the default shown:

| Question | Default |
|---|---|
| container id | the next free one |
| name | `foundry-git` |
| static IP with prefix | `192.168.0.60/24` |
| gateway | read from the host |
| network bridge | `vmbr0` |
| storage (one with snapshots) | the first active one that holds containers |
| disk | 200 GB (it warns under 100 GB) |
| memory | 4096 MB |
| cores | 2 |
| the router's HTTPS address | none: type it, e.g. `https://192.168.0.10:11436`, or your DNS name with a trusted certificate |
| the enrollment code | typing is hidden |
| Forgejo admin user name | `victor` |
| NAS folder for the nightly backups, as the LXC sees it | none (set it later) |

It then:
- checks the router's certificate. One this host trusts by itself (your DNS name) asks nothing. Else it
  shows the SHA-256: answer `y` only when it matches Access → Secrets → Transport;
- reads the router's version with the certificate checked that way, downloads `git-server.sh` of that
  release and checks it against `SHA256SUMS` (it stops when the sums cannot be read;
  `FOUNDRY_ALLOW_UNVERIFIED=1` runs it anyway, an unchecked script as root on the Proxmox
  host: never set it outside a test; `FOUNDRY_LOCAL_INSTALLER=1` uses the copy beside it, for
  developers);
- downloads the Debian 13 template if needed;
- creates the LXC (unprivileged, `nesting=1`, starts at boot);
- runs `git-server.sh install` inside it with the router, the fingerprint, the admin and the code.

At the end it reminds you to set a weekly Proxmox backup of the container (Datacenter → Backup).
When it is there, press **Proxmox backup is set up** on the server's card (Access → Git servers).
Foundry cannot see Proxmox. One day after the enrolment, Fleet and the card say it when nobody has
pressed the button, and they ask you to look again after three months. This is a note, not an alert.

*Or: a Debian 13 LXC you made yourself.* As root inside it (the Add dialog shows this line with
your router's address):

    apt-get update -qq && apt-get install -y -qq curl && curl -fsSLO https://raw.githubusercontent.com/Vipast82/foundry-router/v<release>/install/git-server.sh && bash git-server.sh install --router https://<router>:<https port>

It asks for the code, shows the router's certificate for you to confirm, and asks for the admin's
name and the NAS folder.

**What `git-server.sh install` does**, printing ✓ per step:
1. Installs git, git-lfs, curl, openssl, python3, sqlite3 and unzip.
2. Installs Forgejo: the newest release from codeberg.org, or `--forgejo-version X.Y.Z`. The
   download is checked against Forgejo's published SHA-256 (`FOUNDRY_FORGEJO_SHA256` pins one);
   a mismatch changes nothing.
3. Makes a certificate for the LAN address (10 years) and the server's ssh host key.
4. Writes Forgejo's `app.ini`: HTTPS and git over ssh on the LAN address only (ports 3000 and
   2222), registration closed, sign-in needed to see anything, private repos by default, Actions
   and mail off, mirrors on (10 minutes at least), mirrors only to and from the hosts in
   `ALLOWED_DOMAINS` and never to the LAN (`ALLOW_LOCALNETWORKS = false`).
5. Makes the admin user. Its password is random and shown **once**: store it in your password
   manager, or sign in and change it. Forgejo does not force the change (v0.181.372): until a
   forced change is done it refuses the admin's API token, so the router could not enrol the
   server. Names Forgejo keeps for itself (admin, api, assets, user, org, explore, login, ghost)
   are refused.
6. Makes the admin's API token (`foundry-router-<date>`) and sends it with the code to the router.
   The token is piped to its helper: never printed, never on a command line, never in a file.
7. Turns on the nightly backup timer and the status report every 5 minutes.

Run it again to repair, or to enrol again: both need a new code.

Options of `git-server.sh install`:

| Option | What |
|---|---|
| `--router https://<router>:<https port>` | the router (kept for later runs) |
| `--fingerprint <SHA-256>` | the router certificate's SHA-256, instead of confirming it by hand. `none` forgets the stored one |
| `--code-stdin` | read the code from stdin (needs `--fingerprint`, or a certificate this machine trusts by itself) |
| `--admin <name>` | the Forgejo admin (default `victor`) |
| `--http-port <n>`, `--ssh-port <n>` | default 3000 and 2222 |
| `--backup-dir <folder>` | the NAS folder for the backups |
| `--forgejo-version X.Y.Z` | a Forgejo release instead of the newest |
| `--mirror-domains a,b,...` | where mirrors may push to or pull from (below) |

## 3. What the router checks at enrolment

- The server's address is `https://` and a LAN address given as numbers (10.x, 172.16-31.x,
  192.168.x or an IPv6 ULA). Never loopback, link-local or a public address.
- The router calls the server with the certificate fingerprint the installer sent pinned, and
  the token must belong to that admin, and be an admin's. Five failed checks burn the code. The
  errors never say what answered.
- Only then does it keep the token, in the secret store's `router-only` group. No client key can
  read that group.
- The server gets its own report token (the router keeps only its hash).

Then **Access → Git servers** shows the server: its address, certificate and ssh host key
fingerprints, admin, Forgejo and installer versions, disk, repos, last backup and last report.
**Check now** calls the server with the stored token. Fleet lists git servers in their own card.

## 4. Backups and alerts

- **Every night** (03:15, up to 15 minutes later) `git-server.sh backup` runs `forgejo dump` and
  copies it to the NAS folder in one step (a `.part` file renamed over the target, so a short or
  failed copy never replaces the last good dump). It keeps 14 daily and 8 weekly copies, named
  `forgejo-dump-<host>-<date>.zip`, so two servers can share a folder.
- **No NAS folder:** the dumps stay on the server (`/var/lib/foundry-git/dumps`), and the router
  shows that as a note. To set the folder later: mount it in the LXC, make a new code, and run
  `git-server.sh install --backup-dir <folder>`.
- **Alerts** (one per server, on Access → Git servers → Alerts):

  | Setting (`[git_servers]`) | Default | Alert when |
  |---|---|---|
  | `backup_alert_hours` | 36 | the last backup is older, failed, or none ran that long after enrolment |
  | `offline_alert_hours` | 6 | the server has not reported for that long |
  | (fixed) | 85% | its disk is that full |

  A failed backup is asked for once more before it alerts (v0.181.336).

## 5. On the server

| Command | What |
|---|---|
| `git-server.sh status` | what runs, the address, the last backup and the router |
| `git-server.sh backup` | a backup now |
| `git-server.sh update [--forgejo-version X.Y.Z]` | a backup first, then the newest Forgejo (the old binary is kept and put back if the new one does not start), and this script from the router's release when it matches the signed `SHA256SUMS`. From v0.181.359 it also raises Forgejo's `[attachment] MAX_SIZE` when the router's release has larger files (see below) |
| `git-server.sh restore --from <dump.zip> --yes-replace-everything` | stops Forgejo, moves today's data aside (never deleted) and puts the dump back with its keys. On a new LXC the certificate is new: make a new code and run `install` again |
| `git-server.sh report` | sends the status to the router now (the timer does it every 5 minutes) |

### Forgejo's attachment limit (v0.181.359)

The router's release copy job (Fleet → Setup → Releases → Copy to the git server) uploads each
Foundry-Router release's files, the Foundry Client's installers among them, as release assets.
Forgejo's `[attachment] MAX_SIZE` (MB, Forgejo's default 2048) limits them.
- `install` writes `MAX_SIZE` into app.ini: twice the largest file of the release, in steps of
  256 MB, never below 2048 and never below a number the old app.ini had.
- `update` (run by hand: no timer runs it) changes only that key, and only when the router's release
  needs more. It never lowers it. Forgejo restarts only when the value changed. A server whose
  `git-server.sh` is older than v0.181.359 needs `update` twice: the first run updates the script.
- `[repository.upload]` is for files uploaded into a repository in the web UI, not release
  assets, so it is left alone. Forgejo serves HTTPS itself: there is no proxy to configure.

## 6. Repos made by Foundry

On the **New Roblox game page**, "Where the repo lives" offers the LAN git server once one is
enrolled. Foundry then makes the repo itself:
- A private, empty repo. A user's repo is always under the Forgejo user of the same name; an
  admin may pick another owner and repo name.
- **Forgejo users are made for you (D47, v0.181.339).** When the repo goes under the name of the
  Foundry user the game is for (its owner, or who makes it) and that Forgejo user does not exist
  yet, the router makes it with sign-in prohibited and a random password it does not keep. Any
  other owner must already exist. To let such a user sign in to Forgejo: Site administration →
  User accounts → edit the user, allow sign-in and set a password.
- A new write deploy key. Its private half goes into the game's secret group as
  `GIT_DEPLOY_KEY`, where the owner's workstation installer reads it.
- The first settings draft gets the Git hosting card: `git_hosting lan`, `git_provider forgejo`,
  `clone_url ssh://git@<server>:<ssh port>/<owner>/<repo>.git`, `repo_key_secret
  GIT_DEPLOY_KEY`, the pinned ssh host keys and `web_url`.

Access → Git servers → **Repos made by Foundry** lists them:
- **Rotate key** makes a new deploy key, stores it over `GIT_DEPLOY_KEY`, then removes the old one
  from the repo. Machines take the new key at their next secrets pull.
- **Forget**: the repo is no longer the game's, and its id can be used again. Its deploy keys are
  removed from the repo; the repo itself stays on the server (delete it in Forgejo if nobody
  wants it). Stop the game's mirrors first. Refused while the secret store is locked.

Removing a never-deployed game keeps its repo, mirrors and deploy key; the id stays taken until
Forget.

## 7. Mirrors

One primary plus a mirror the git server keeps. The coordinator never pushes to a mirror, and a
failing mirror never stops a sprint.

- **Push mirror** (LAN primary, GitHub mirror): the LAN repo pushes on every change, and every
  `push_mirror_hours` anyway. It needs a token that may push (a GitHub fine-grained token with
  Contents: read and write).
- **Pull mirror** (GitHub primary, LAN mirror): the server copies the other repo every
  `pull_mirror_minutes`. A public repo needs no token. The server copies the whole repo before
  it answers; the router waits up to 30 minutes, and adopts the mirror if the copy finishes later.

Where to set them up:
- An admin: Access → Git servers → **Mirrors**: the server, the game, the kind, the Forgejo
  `owner/repo`, the other end's https clone URL, and the token's secret name. **Sync now** syncs
  one at once; **Stop** takes a push mirror off the repo (a pull mirror's repo stays as a copy and
  stops syncing).
- A game's owner, on the New Roblox game page: **GitHub mirror…** (one push mirror for the repo
  made with the game) or **LAN copy…** (one pull mirror of the game's GitHub repo, under the
  owner's own Forgejo user). The page also asks for either when the game is made ("both"). It is
  set up after the game exists, because its token goes in the game's own secret group. **Put into
  draft** writes the mirror's Git hosting keys into the game's draft
  settings (to check and deploy); nothing deploys by itself.

The rules:
- The token is a secret named like `GITHUB_MIRROR_TOKEN` (any name ending in `MIRROR_TOKEN`) in the
  game's own group on Access → Secrets. Never the router's group, the shared group or a lane group.
- At most 5 mirrors per project.
- The other end is an https URL with no user, password or port, on a host of **Mirror hosts**
  (Access → Git servers → Alerts; default `github.com`, `codeberg.org`, `gitlab.com`, and names
  below them). Public host names only: LAN names (`.lan`, `.local`, `.internal`, `home.arpa`,
  `.localdomain`, `.home`, `.corp`, `.test` and similar), wildcard-DNS names (`nip.io`, `sslip.io`
  and similar), IP addresses, and a public suffix itself (`co.uk`, `com.au`, `github.io`,
  `pages.dev` and similar) are refused. A name below one, such as `git.example.co.uk`, is fine.
  The router's list takes no `*.` names: a name already covers the names below it.
- The server keeps its own list: `ALLOWED_DOMAINS` in its `app.ini`, set with `git-server.sh
  install --mirror-domains github.com,*.github.com,...` (default GitHub, Codeberg and GitLab, with
  `*.` names). It applies the same rules. A host on the router's list but not on the server's is
  refused by the server: keep both the same.
- A LAN repo over 2 GB hits GitHub's per-push limit in a push mirror (Forgejo pushes it in one go).
  Foundry reads the repo's size first and refuses with that reason. You can still go on, for a repo
  that is on GitHub already. Forgejo's size counts large files (LFS) too.
- When Foundry pushes a game to GitHub, it asks the LAN server to sync that game's copy at once
  (three tries within six minutes). The interval stays for pushes from anywhere else.

Settings on Access → Git servers → Alerts:

| Setting (`[git_servers]`) | Default | What |
|---|---|---|
| `push_mirror_hours` | 8 (1-168) | how often a push mirror pushes anyway. Push mirrors made from then on use a new value (Forgejo cannot change one in place) |
| `pull_mirror_minutes` | 10 (10-10080) | how often a pull mirror copies. A change reaches every pull mirror Foundry watches at once; one not reached takes it at the hourly mirror check |
| `mirror_lag_hours` | 24 | a mirror this far behind, failing, gone, or never synced raises its alert |
| `mirror_hosts` | `github.com`, `codeberg.org`, `gitlab.com` | where a mirror's other end may be |

## 7b. The read-only release account (v0.181.362)

The git server asks for a sign-in to view anything, and that stays so. Machines that read releases from
the LAN copy need an account for it. Fleet → Setup → Releases → Read-only account makes one
(`foundry-release-read`) with one press. The router gives its token to machines only while the source
**Both** is in effect (v0.181.363, see 7c).

**Needs:** Forgejo 16 or newer, the local source saved on the Releases card, the git server enrolled, the
secret store unlocked, and the release copy there (Copy now).

**What it can do:** read the release copy, which is a copy of the public GitHub repository. Its token
has the `read:repository` scope only and is limited to that one repository. The account is restricted, is
no admin, and may make no repositories or organisations. Nobody keeps its password.

**What it can see besides the release copy:**

- the topic labels of every repository on that git server, private ones too (the labels, not the
  repositories' names);
- the user names the release copy itself shows (who may write to it), and whether a user name exists.

Do not put anything private in a topic label or a user name. The router's admin token is never handed
out.

**What the router checks:** with the new token, against the real server, before the token is stored, and
once a day after: it can read the release copy and download from it; it is refused on two other
repositories (`foundry-read-check-private` and `-public`, made for this under the git server's admin: keep
them), on the user search and user list, and on every write. When something is open that must not be, the
token is deleted, nothing is handed out, and an alert says what. When a check fails another way or cannot
be decided, the token is kept but not handed out, and tried again each hour. With no finished check for
72 hours it is not handed out either.

**Who gets the token, while Both is in effect:** only a machine or app with a Foundry key of this router (or
a workstation or slot being enrolled with its one-time code), and only over the router's own https. Keys for models
only (scopes `inference` and `media`: what Kilo, OpenCode and a slot's agents use), slot lanes keys, agent
tokens and the operator chat never get it. Whoever has the
token can read the release copy, list the topic labels and test user names, as above.

**Changing it:** New token makes a new one and deletes the old one. Remove deletes the token; the Forgejo
user stays (delete it in Forgejo if you want it gone).

## 7c. Use the LAN copy (v0.181.363)

On Fleet → Setup → Releases, in this order:

1. Access → Secrets → Transport: the router's https listener is on and running (turning it on needs a
   router restart).
2. Save the three local fields, with **GitHub** still the source.
3. Press **Copy now**, and turn on **Copy automatically every hour**.
4. Make the read-only account (7b).
5. Press **Check sources**. Both sources must answer `ok` with equal SHA256SUMS.
6. Choose **Both** and save. The router refuses it, with the reason, until step 5 was clean in the last
   24 hours, for the release it runs and for exactly these fields.

Then the Foundry Client and the workstation and slot installers read both sources, when they reached the
router over https with its certificate's fingerprint. They stop, and change nothing, when the two name
different commits for a release. When the LAN copy does not answer, or asks for an account the machine
did not get, GitHub is used.

**While GitHub is down.** The LAN copy alone counts only for a release signed by the release key
(v0.181.365 and later, docs/RELEASE_SIGNING.md). So with Both, an enrolled machine that runs v0.181.365 or
later can update from the LAN copy then. A Linux slot host needs one `setup-host.sh --repair` first: that puts
v0.181.365's `foundry-slot` in place (docs/RELEASE_SIGNING.md). The router itself cannot be updated, and a new machine cannot get
its first script.

**These stay on GitHub:** `router.sh` and the router's own deploy, the commands the router shows, each
installer's own first script and its SHA256SUMS, and the git server's installer and its updates.

## 8. Old admin tokens (D53)

Each enrolment, and each enrolment that failed, leaves a `foundry-router-<date>` token in Forgejo.
Only the newest is the one the router holds. Remove the others by hand: sign in to Forgejo as the
admin, **Settings → Applications**, delete the older `foundry-router-*` tokens. Never edit
Forgejo's database for this.

**Remove** on Access → Git servers takes the token out of the router's secret store and stops
watching the server's mirrors. The server keeps running and the token still works on it: delete it
in Forgejo the same way.

## Troubleshooting

| Message | Fix |
|---|---|
| "...is not signed, or its signature could not be read" | the release files are not up yet (they come about half an hour after the tag), or the release's signing failed: docs/RELEASE_SIGNING.md, "When the signing fails" |
| "cannot download git-server.sh for v..." or "cannot read v...'s SHA256SUMS" | the release is not pushed, or its files are not up yet: push it, wait half an hour, run again |
| "the git server enrols over HTTPS only" | use the router's HTTPS address (Access → Secrets → Transport) |
| "the router's certificate is not the one pinned" | the fingerprint does not match the router: check Access → Secrets → Transport. To use your DNS name with a trusted certificate instead, run `install --router https://foundry.example.com --fingerprint none` ([INSTALL_ROUTER.md](INSTALL_ROUTER.md), section 6) |
| "the router's certificate is not trusted here" | no fingerprint is stored, and this machine does not trust the certificate (the reason stands in brackets). Is the proxy's certificate renewed, and is the address the DNS name it is made for? |
| "the router refused the enrolment: ...secret store is locked" | unlock it on Access → Secrets and run again (the code still works) |
| "unknown, used or expired enrollment code" | **New code (install again)** on the server's card |
| "not enrolled (Forgejo runs; ...)" | fix the reason and run `install` again, with a new code if it was spent. The token made for that try stays in Forgejo: remove it (section 8) |
| "Forgejo did not answer at ..." | `journalctl -u forgejo` in the LXC |
| "no report for N h" alert | is the LXC on? `git-server.sh report` in it says why a report fails |
| "the last backup failed" alert | `git-server.sh status`; is the NAS folder mounted and writable? `git-server.sh backup` tries again |
| a mirror's other end is refused | add its host to Mirror hosts on the router **and** to the server's `--mirror-domains` |
