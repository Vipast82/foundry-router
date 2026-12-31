# Re-authenticating Meridian from the UI (no SSH)

> **Important — read first.** `oauth source NULL` / "usage figures unavailable" is
> **not** an auth failure and re-login will **not** fix it. Confirmed live on
> Meridian 1.45.0: `/v1/usage/quota` returns 200 but `sources.oauth` and
> `utilization` are null while `/health` shows `loggedIn: true` — Claude works,
> Meridian just isn't reporting Anthropic's usage window. **Test Meridian Auth**
> reads `/health.loggedIn` for the real auth state and shows the usage gap
> separately. Only re-authenticate for a genuine **not logged in** / token-expiry
> state, described below.

When a login runs out, the owner signs that account in again on the router's page: **Backends → Claude sign-in**.
Each Claude account behind Meridian has its own row there.

## Claude sign-in, per account

| the row shows | meaning |
|---|---|
| signed in / needs sign-in | what Meridian says about this connection's profile (`GET /profiles/list`), and when it last looked |
| sign in again by | when the sign-in runs out |
| the same account as … | another connection's profile holds the same Claude account |
| not known | Meridian did not answer, is older than 1.80, has no such profile, or the connection names none while there are several |

**Sign in again**

1. Press it in the account's row. The profile is the connection's own; there is nothing to type.
2. Open the link **in a private window** and sign in with the account that belongs there. A browser that is signed
   in to another Claude account would put that one into this profile.
3. Paste the code Claude shows and press **Finish**. The router hands it to Meridian and then looks at this profile's
   state. No model is called.

**Renew token** asks Claude for a new token for this profile, without a sign-in. Meridian does this by itself; it helps
after an outage.

**In time:** an alert comes 7 days and 1 day before a sign-in runs out, and when an account is signed out: two looks in a row,
a minute apart, have to say so, and a call that works afterwards ends it. It
names the connection. A signed-out account takes no work: the next Claude account or the next model on a persona's list
goes on, and the other accounts are untouched. The state is read every ten minutes, and every minute while an account is
signed out.

Only the owner can sign in or renew (the same proof as for a usage stop, USAGE_GUARD.md). A chat, a session and a tool
cannot, and they do not see this list. The link and the code are not stored, logged or put in an alert; the e-mail
address and organization that Meridian also tells are not kept or shown there.

Meridian 1.80 and later does this over HTTP with the connection's own key (`/profiles/login/start` and `/complete`). An
older one needs the companion below.

## Real usage window — including Claude **Pro** (the important one)

Meridian's own `/v1/usage/quota` returns null usage for non-Max plans (it *skips*
the OAuth usage fetch for non-claude-max profiles as of v1.57.1). But Anthropic's
`GET /api/oauth/usage` **does** serve Pro accounts — it returns the real
`five_hour` / `seven_day` utilization and Extra-Usage credits (the same numbers
the Claude app shows). Foundry pulls it directly through the companion:

1. Update the companion so it has the `/usage` endpoint — re-run the installer
   (`contrib/meridian-auth-service/install.sh`) or re-copy the script, then
   `systemctl restart meridian-auth`.
2. In **Backends → Claude sign-in → Auth companion**, set
   **usage profile** to your Meridian profile name (e.g. `victor`) and Save.

(With several Claude accounts this router-wide profile counts only for the connection
that names the same one; see *Several Claude accounts* in USAGE_GUARD.md.)

Foundry then polls `POST {companion}/usage` (which reads the profile's current
OAuth token from Meridian's credentials and calls `/api/oauth/usage`), and the
real window drives everything: the **Test Meridian Auth** readout, the brain's
usage-aware routing, and the **conservation guardrails** (`conserve_*_at`) — so
"use Claude until the window fills, then fall back to local" works on Pro too.
Companion env: `MERIDIAN_PROFILES_DIR` (default `/root/.config/meridian/profiles`).

## The companion on Meridian's machine

Needed for the sign-in with a Meridian before 1.80, and to read the usage as described above. The login is a program on
that machine that asks for the code, so a small service there runs it.

**After an update of the router to v0.181.425, run its installer again.** From then on the companion gives a profile's
files back to the user they belonged to after each login and renewal. Meridian runs as a user of its own, and files of
root's stop it from renewing the token. The page says when the companion is too old for that.

### Install the companion (on the Meridian LXC/host)

`meridian` is a host CLI (you run it after `pct enter`), so the companion runs on
that host next to it — stdlib only, no pip install. **One-line install** (as root,
writes a systemd unit and starts it):

```bash
curl -fsSL https://raw.githubusercontent.com/Vipast82/foundry-router/main/contrib/meridian-auth-service/install.sh | bash
```

It prints the **URL + token** to paste below. Since v0.181.376 a new install listens on `127.0.0.1`
unless you give another address. When Foundry runs in Docker, or on another machine, it cannot reach
that: answer the question with this machine's LAN address, or set `MERIDIAN_AUTH_BIND` to it. An
install from before keeps its address and token. (Without the installer: run it in the
foreground to try it: `MERIDIAN_AUTH_TOKEN=$(openssl rand -hex 16)
MERIDIAN_AUTH_BIND=0.0.0.0 python3 contrib/meridian-auth-service/meridian_auth_service.py`.) Same trust model as the gateway inspect companion: it
runs host commands **and touches live Claude credentials**, so keep it
localhost-bound and firewall it to Foundry Router's host only. Run it under a
process manager (systemd/pm2) if you want it always available.

Then in Foundry: **Backends → Claude sign-in → Auth companion →** set the
URL (e.g. `http://192.168.0.114:8898`) and the token, **Save**.

### How it works

The login is a two-step exchange because of the paste-back:

- `POST /login/start` spawns `meridian profile login <profile> --headless`,
  scrapes the first `https://…` URL from its output, and **holds the process
  open** on its stdin prompt, returning a `session_id` + the URL.
- `POST /login/complete` writes your pasted code to that held process's stdin and
  returns the result. Sessions expire (`MERIDIAN_LOGIN_TTL`, default 600s).

The pasted code is a short-lived OAuth authorization code; it transits Foundry's
admin backend once and is not stored. `GET /health` tells the companion's version. Profile names and codes are constrained to
safe character sets before they reach the command line.

### Companion env vars

| Var | Default | Meaning |
|---|---|---|
| `MERIDIAN_AUTH_BIND` | `127.0.0.1` | bind address |
| `MERIDIAN_AUTH_PORT` | `8898` | port |
| `MERIDIAN_AUTH_TOKEN` | — | bearer token (strongly recommended) |
| `MERIDIAN_BIN` | `meridian` | CLI binary |
| `MERIDIAN_URL_TIMEOUT` | `60` | seconds to wait for the sign-in URL |
| `MERIDIAN_LOGIN_TTL` | `600` | seconds a pending login is held |
