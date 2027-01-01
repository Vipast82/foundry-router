# Web tools: Scrapling, Camoucat, Crawl4AI, Botasaurus

One Docker stack for `general-ai` (192.168.0.114) that gives the AI its web scraping tools through
Foundry-Router.

| Tool | Use it for | How the AI reaches it |
|---|---|---|
| **Scrapling** 0.5.4 | The everyday tool: fetch a page as Markdown or text, pick parts of it, click and fill in | MCP, port 8981 |
| **Camoucat** 0.5.13 (was Camoufox) | A second browser, Firefox instead of Chromium, for sites that do not work in Scrapling's | MCP, port 8982 |
| **Crawl4AI** 0.9.7 | A page as clean Markdown. The Router's Research Agent uses it | MCP (SSE), port 8983, optional |
| **Botasaurus** 4.0.97 | Scrapers written for one site and run again and again | Not by itself: a job you start |

They overlap. Scrapling also makes Markdown, also has a browser that is hard to detect, and can
also run dedicated scrapers. Start with Scrapling and add the others when it is not enough.

## Install

On `general-ai`, with this folder copied there:

```bash
cd web-tools
cp .env.example .env
sed -i "s/^WEB_TOOLS_TOKEN=.*/WEB_TOOLS_TOKEN=$(openssl rand -hex 32)/" .env
docker compose up -d --build
docker compose ps          # fence and camoucat "healthy", scrapling "Up"
```

Then add `scrapling` and `camoucat` to the Router with the values in
[`router-mcp-servers.yaml`](router-mcp-servers.yaml), and set the token of each in the web UI.

Disk: about 2.5 GB for Scrapling, 2 to 3 GB for Camoucat, 8.5 GB for Crawl4AI. Memory: each tool
may use up to 3 GB (Crawl4AI 4 GB) while a browser is open; change it in `.env`.

### Which persona may use what

Listing a server gives it to no persona by itself, **except** to a persona whose tools are `"*"`
(every server). Add `"!scrapling"` and `"!camoucat"` to those that should not have them.
The same goes for the Router's own MCP address `/mcp/`: AnythingLLM and other clients connected there
see every server. Give them a profile (`/mcp/p/<name>/`) if they should not see these.

A persona that only reads pages:

```json
[{"server": "scrapling", "tools": ["browser_fetch_once"]}]
```

Your own persona, with everything: `["scrapling", "camoucat"]`.

Two of Scrapling's tools need a second look before you grant them:

- `make_request` and `session_make_request` can also POST, PUT and DELETE, but Scrapling labels them
  read-only, and the Router trusts that label. It may also repeat such a call after a dropped
  connection.
- `browser_evaluate` runs JavaScript the model wrote, in the page.

All of these tools send data out of the network. They are `egress` in the Router plan: not for work
chats or the household before the privacy gate (A1 to A3) is in place.

### Moving Crawl4AI here (optional)

`general-ai` already runs a Crawl4AI. Look at its version first. Everything before 0.9.0 lets anyone
who can reach it read addresses inside your network through it (CVE-2026-57573), and 0.9.1 to 0.9.7
closed more holes of that kind.

1. Put `COMPOSE_PROFILES=crawl4ai` in `.env`, then `docker compose up -d`. It runs next to the old
   one, on port 8983.
2. In the Router, change the `crawl4ai` entry to the one in `router-mcp-servers.yaml`. The name and
   the tool `md` stay the same, so the Research Agent needs no change.
3. When research works, stop the old container. To go back, restore the old entry.

Since 0.9.0 callers can no longer send JavaScript, cookies, headers or proxies to it. `execute_js`
is still listed but switched off. Use Scrapling for that.

## The fence

A page can contain text that tells a model to open `http://192.168.0.x/`. So every tool runs inside
the network of a small `fence` container that refuses all private addresses and lets the public
internet through. It checks the address a connection really goes to, after DNS and redirects;
Scrapling's own check only reads the URL. Without the rules, a harmless-looking name that points to
the home network was read by Scrapling in the test; with them it is refused.

What follows from it:

- The tools cannot open your own services (Mealie, TrueNAS, the Router). That is the point.
- DNS goes to 1.1.1.1 and 9.9.9.9, not to your own server. Change `DNS_1` and `DNS_2` in `.env` for
  other public ones.
- After `docker compose restart fence` the tools restart with it. If the fence ever stops by itself,
  run `docker compose up -d --force-recreate`.

## A scraper of your own (Botasaurus)

```bash
docker compose run --rm scraper jobs/example_books.py
```

reads two pages of a practice site into `scraper/output/books.json`. Copy the file in
`scraper/jobs/`, change the address and the part that picks the data. It needs no rebuild. A cron
line on the host runs it on a schedule.

Botasaurus' last release on PyPI is from January 2026. For a new scraper, Scrapling is the better
maintained choice.

## Not for food-companion

Its browser shows Walmart's check to a person and does not get around it; that is a rule in its
`docs/adding-a-store.md`. Scrapling and Camoucat are made to avoid such checks, so they stay out of
it. For other sites: respect their terms, and keep the pace low (`pace_seconds`).

## Update

Scrapling and Crawl4AI are pinned by digest in `compose.yaml`, Camoucat in `camoucat/package.json`
(run `npm install --package-lock-only` there after a change), Botasaurus in
`scraper/requirements.txt`. After a change: `docker compose up -d --build`, then the test.

## Test

`test/smoke.py` calls every tool through the Router's own MCP code. It checks that a wrong token is
refused, that a page that needs JavaScript comes back complete, and that the home network cannot be
reached by address, by name or by redirect. The workflow `.github/workflows/web-tools.yml` runs it
on every pull request that changes this folder, with a real site added.
