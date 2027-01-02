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

The router can do this by itself every night, onto another machine: [BACKUPS.md](BACKUPS.md).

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

From v0.181.404 on the router can update itself from its page (Overview -> Update), also a plain git
checkout that runs with `docker compose`. Run this once in the router's folder on its machine, as root:

    bash install/router-update.sh setup

Without that service, one command there updates it each time, also as root:

    bash install/router-update.sh now

docs/ROUTER_UPDATE.md says what it does, who may start it and how it goes back. Use one way or the
other for an update, not both at once. By hand, for an install made with `router.sh`:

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

## 6. Behind a reverse proxy (optional)

You can reach the router at a name of your own, for example `https://foundry.example.com`, through a
reverse proxy that ends HTTPS and passes the requests on. The router's own ports keep working beside it.

- **Workstations, slots and git servers can use the name too** (from v0.181.379), when its certificate is
  one that computers trust by themselves. See "Machines and certificates" below.
- **Before the router can be reached from outside your network, turn users on** (Access → Users), or put a
  sign-in on the proxy. Without either, anybody who finds the name has your admin pages.

Fill in both fields on **Access → Secrets → Transport**, as an admin:

| Field | What to write |
|---|---|
| trusted proxy address | the address the proxy calls the router from, e.g. `192.0.2.10`. Open the page through the proxy: it shows that address. A network may be at most `/24` (IPv6: `/64`) |
| public address | `https://foundry.example.com`, with a port when it is not 443, and no path. The host name check, the origin check, links and the install commands use it, while a trusted proxy is set |

Both are empty by default, and then nothing changes. When the page asks for it, restart the router once;
until then neither is used. (With users on they work at once.) Do that before you turn users on through
the proxy. A change that would shut out the page you save it from is refused: save it on the router's own
address then. A restore of an older configuration and an import never change the two fields.

**What the proxy must send**

- `X-Forwarded-Proto`: `https` when the browser came over HTTPS. The proxy sets it itself and never
  passes on what the caller sent.
- `X-Forwarded-For`: the proxy adds the caller's address at the end. While users are on, the address
  allow-list and the sign-in limits use it. Without it the allow-list refuses everybody behind the proxy.
- `Host`: best left as the browser sent it.
- `X-Forwarded-Host`: the same name, set by the proxy, so that what the caller wrote there is not
  passed on.

nginx, on a machine at `192.0.2.10`, with the router at `192.0.2.20`:

    server {
        listen 443 ssl;
        server_name foundry.example.com;
        ssl_certificate     /etc/ssl/foundry.example.com.crt;
        ssl_certificate_key /etc/ssl/foundry.example.com.key;
        client_max_body_size 0;
        location / {
            proxy_pass http://192.0.2.20:11435;
            proxy_http_version 1.1;
            proxy_set_header Host $http_host;
            proxy_set_header X-Forwarded-Host $http_host;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_buffering off;
            proxy_read_timeout 1h;
        }
    }

Caddy sends these headers by itself: `reverse_proxy 192.0.2.20:11435` is enough.

Traefik (file provider) sends them by itself too. It drops the ones a caller wrote, as long as you do not
set `forwardedHeaders.insecure`; list an address in `forwardedHeaders.trustedIPs` only when another
proxy of yours stands before Traefik (then name both as trusted here). The longer `readTimeout` is for
large uploads: Traefik stops a request that takes over 60 seconds to come in.

    # traefik.yml
    entryPoints:
      websecure:
        address: ":443"
        transport:
          respondingTimeouts:
            readTimeout: 1h
    providers:
      file:
        filename: /etc/traefik/foundry.yml

    # /etc/traefik/foundry.yml
    http:
      routers:
        foundry:
          rule: "Host(`foundry.example.com`)"
          entryPoints: [websecure]
          service: foundry
          tls: {}
      services:
        foundry:
          loadBalancer:
            servers:
              - url: "http://192.0.2.20:11435"
    tls:
      certificates:
        - certFile: /etc/ssl/foundry.example.com.crt
          keyFile: /etc/ssl/foundry.example.com.key

**Good to know**

- Only the trusted address may say that a request came over HTTPS, and for whom. The same headers from
  any other machine change nothing, and `X-Forwarded-Host` from it neither. Trust the proxy alone, not
  the network your computers are on.
- The way from the proxy to the router is plain HTTP, and passwords and keys travel on it. Keep both on
  one machine or on a network you trust, or let the proxy call the router's HTTPS port. Then the DNS name
  needs the HTTPS listener too: leave it on. The page asks, or refuses, when you switch it off.
- **A router in Docker** (the usual install) can see every client as Docker's gateway, for example
  `172.18.0.1`. Trusting that address would trust everybody, so the page refuses it. When the page shows
  the gateway instead of your proxy, put the proxy on the router's Docker network and use the proxy
  container's own address, or run the router with the host's network. The router knows a bridge network
  by its link (`veth`); with an address of its own on your LAN (`macvlan`, `ipvlan`) the gateway is your
  LAN's router and nothing is refused. When it cannot tell, it takes the address and the page warns.
  A visitor reported with that address then still counts as a home address.
- **A proxy in Docker needs a fixed address.** Docker gives out a new one when containers start in another
  order, and another container could then get the one you trust. In a compose file:
  `networks: {proxy: {ipv4_address: 172.18.0.10}}`, on a network with its own `subnet`.
- **A proxy in Docker can itself see every visitor as its own gateway**, and then says so to the router. The
  gateway of the router's own Docker networks counts as "address unknown", and the allow-list refuses it. For a
  proxy on another Docker host or network the router cannot tell: everybody would look like one address on
  your network. Check the address on the Transport page from a phone that is not on your network, and give the
  proxy the host's network (`network_mode: host`) when it is wrong.
- A program on the proxy's own machine that calls the router directly, without these headers, is treated
  as before.
- **Install commands** come in two kinds when both fields are filled in: **through your DNS name**, without
  a fingerprint, and **in your own network**, for the router's own port. The one for the way you opened the
  page comes first. On a page opened through the proxy the router cannot see its own address, so the second
  kind says `ROUTER-ADDRESS.invalid`, a name that never resolves: write the router's address on your
  network there.
- **Your DNS name is enough; the router's own HTTPS listener may stay off,** when the proxy calls the plain port. Do both of these on a page you
  opened through the proxy:
  - **Turn users on.** When machines are set up on this router, the public address must be filled in.
    Machines that use plain HTTP go on as before: they have keys and do not sign in.
  - **Refuse plain HTTP for secrets.** This cuts off a machine that still reads its secrets over plain HTTP,
    so the page refuses it and names those machines. Give them the public address first.
- The router uses no websockets, so the proxy needs no setting for them.
- Wrong sign-in tries are counted per address, a global IPv6 address by its `/64`
  network: devices with global IPv6 addresses in one `/64` (usually everybody in one home) share a count.
  A device's local IPv6 address (`fe80::`, `fc00::/7`) counts by itself.

**The address, with or without `https://`**

Write the whole address, with `http://` or `https://`. When you leave that out, the installers and the
client's Setup page decide like this, so that a one-time code does not go over plain HTTP to a public name by mistake:

| You type | It becomes |
|---|---|
| `foundry.example.com` (a DNS name alone), or any address with port 443 or 11436 | `https://` |
| `192.168.0.10`, `localhost`, `router` (an IP address or a single name) | `http://`, as before |
| any address with port 11435, and an IP address, a single name or a home name (`router.lan`) with another port | `http://`, as before |
| a home name alone: it ends in `.lan`, `.local`, `.home`, `.internal`, `.localdomain`, `.localhost` or `.home.arpa` | nothing: it stops and asks you to write which |
| a DNS name with another port, `foundry.example.com:8443` | nothing: it stops and asks you to write which |

**A sign-in on the proxy itself** (Authelia, Authentik, basic auth and the like)

Machines have a key and cannot pass such a sign-in. Leave these paths out of it, or machines cannot use the
name:

| Path | Who uses it |
|---|---|
| `/health` | the installers, and checks that the router answers |
| `/v1/` | workstations, slots, git servers, and apps that speak the OpenAI or Anthropic way |
| `/media/` | pictures, sound and video, also the links in chats |
| `/mcp` | tools: Foundry-MCP and `/mcp/media` |
| `/api/` | only apps that speak the Ollama way |

On these paths the router then checks the key by itself. So turn users on, or make keys required
(Access → Clients & Keys), before you leave them out. Keep `/ui`, `/admin` and `/auth/` behind the sign-in.
Machines follow no redirect: they stop and say so, because the key would go to where it points.

### Machines and certificates

There are two ways for a machine to know that it talks to your router.

| Address | What the machine checks |
|---|---|
| your DNS name, `https://foundry.example.com` | the certificate, as a browser does: signed by an authority this machine trusts, made for this name, and in date. Nothing is asked and no fingerprint is stored, so a renewed certificate changes nothing |
| the router's own port, `https://<router>:11436` | the fingerprint. The router made this certificate itself, so no machine trusts it alone. You give the fingerprint, or the installer shows it and asks |

- **A fingerprint decides alone.** When one is given or stored, only that certificate counts, trusted or not.
  Machines that have one keep it, also after an update.
- **No fingerprint and the check fails:** the installer says why, shows the fingerprint and asks. Say no when
  you gave your DNS name: a trusted certificate asks nothing, so something is wrong. Without somebody to
  answer it stops. Nothing is sent before the answer, no code and no key.
- **A pinned machine stays pinned.** The fingerprint comes from you or from the machine's own settings, never
  from what the router answers. A repair, or a project more, through your DNS name leaves it as it is. Only
  a new enrolment of a workstation with another router takes the old router's fingerprint away.
- **To move a pinned machine to your DNS name,** update it to v0.181.379 or later first (older programs cannot
  do without a fingerprint). Then run its installer again with the new address and `--fingerprint none`: that
  forgets the stored one. Then only a trusted certificate counts: when the check fails, the installer stops and
  asks nothing. A git server also needs a new code (Access → Git servers); the others need none.

  | Machine | Command |
  |---|---|
  | workstation, Linux | `workstation.sh --repair --router https://foundry.example.com --fingerprint none` |
  | workstation, Windows | `workstation.ps1 -Repair -Router https://foundry.example.com -Fingerprint none` |
  | Studio slot, also one on a workstation | `setup-host.sh --repair --router https://foundry.example.com --fingerprint none`, Windows: `slot.ps1 -Repair -Router https://foundry.example.com -Fingerprint none` |
  | git server | `git-server.sh install --router https://foundry.example.com --fingerprint none` |

  On a workstation this changes the address in the client's settings and in each project's `project.toml`,
  `kilo.jsonc`, `opencode.jsonc` and media settings, and restarts a running client. Only
  the old address is replaced; a file that still names another router address is listed, and you change that
  one yourself.
- **Before you switch the router's HTTPS listener off, or change its port, move the machines that use it.** The
  page names the machines whose last read of the secrets came over it and asks before it saves. A git
  server is not in that list: Fleet shows it as offline when it was cut off.
- **A certificate authority of your own** works when the machine's system trusts it. On Debian and Ubuntu put
  its certificate in `/usr/local/share/ca-certificates/` (the name ends in `.crt`) and run
  `update-ca-certificates`, inside a new container too. On Windows add it to the trusted root authorities. A
  Studio slot's container uses its host's list. Kilo and OpenCode have a list of their own: on a workstation
  set `NODE_EXTRA_CA_CERTS` to the authority's file for them.
- **Windows gets some public authorities only when it first needs them.** The installers and the Foundry
  Client's Setup page let Windows ask for the address once before they give up. No code or key goes with that.
- The Foundry Client uses Windows' own list, and on Linux the system's (`/etc/ssl/certs`). On a Linux that
  keeps it elsewhere, start the client with `SSL_CERT_FILE` set to the list's file.

## Troubleshooting

| Message | Fix |
|---|---|
| "Docker does not start" | in a Proxmox LXC, set `features: nesting=1,keyctl=1` and restart the LXC |
| "the router did not answer within 3 minutes" | `docker logs foundry-router` |
| "wrong passphrase for this backup" | the BACKUP passphrase (typed when the backup was made), not the secret store's |
| "this backup is from router vX, newer than this router" | `router.sh --upgrade --version X`, then restore |
| the wizard does not open | it opens only on a new router; the **Setup** button in the full UI opens it any time |
| "sign in over HTTPS" at the public address | the proxy's address is not the trusted one, or it does not send `X-Forwarded-Proto: https`: Access → Secrets → Transport shows what the router sees (section 6) |
| "a redirect to …, which is not followed" | the address must be `https://`, or the proxy asks for its own sign-in on a path that machines use (section 6) |
| "write http:// or https:// before it" | a home name alone, or a DNS name with a port of its own, can be either: write the whole address (section 6) |
| "the reverse proxy did not say which address this one comes from" | the proxy does not send `X-Forwarded-For` (section 6) |
| a restore went wrong | the replaced files are in `data/restore/previous/`: stop the router, copy them back, start it |
