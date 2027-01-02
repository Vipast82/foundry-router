# Foundry Router

**One address for all your AI models, your own and the ones you subscribe to, with a live picture of everything they do.**

Foundry Router runs on your own network. Chat apps and coding tools connect to it as if it were a single model server. Behind it are your graphics cards, your Claude and ChatGPT subscriptions, and OpenRouter if you want it. The router picks the model for each request, keeps the subscriptions from being used up, gives every model the same tools, and shows it all on one page. On top of it runs a software factory that takes a queue of approved tasks and builds, tests and reviews them one after another.

![The live dashboard: programs, personas, models and tools as a moving map](docs/images/dashboard-live.webp)

*All pictures on this page come from a demo router with made-up data.*

**On this page:** [What it can do](#what-it-can-do) · [The dashboard](#the-dashboard) · [The software factory](#the-software-factory) · [Install](#install) · [Connect your programs](#connect-your-programs) · [Safety](#safety) · [Documentation](#documentation)

## What it can do

### One address for every model

- **Works with what you already use.** It speaks the Ollama, OpenAI and Anthropic APIs, so Open WebUI, AnythingLLM, Kilo Code, Cline, OpenCode and most other programs only need a new address.
- **Your hardware and your plans together.** Ollama, llama.cpp, vLLM and other OpenAI-style servers, Claude through a [Meridian](docs/MERIDIAN_AUTH.md) bridge, ChatGPT through [CLIProxyAPI](docs/CLIPROXYAPI.md), the Anthropic API and OpenRouter.
- **Personas instead of model names.** `Foundry-Chat` or `Foundry-Coding` is a set of rules: which models, in which order, with which tools and how much context. Change the model behind it once and every program follows. A persona never answers from a model outside its list.
- **Goes on when something fails.** Servers are health-checked, and work moves to the next model the persona allows. A small local model can choose per request, or plain rules do it.
- **Order in the queue.** A person waiting for an answer goes before background work, and short jobs can take a side lane.

### Keeps an eye on usage and cost

- **Prompt caching is always on**, for every kind of server that supports it, so a long conversation is not paid for again on every call.
- **Usage safeguards.** When a subscription is used too fast, or conversations stop coming from the cache, everything that runs by itself is stopped until the owner has looked at the cause and lets it go on. Your own chats keep working.
- **Budgets and cutoffs** per server, persona and program, and a page that says what your traffic would cost on a paid service or on your own hardware.

### Tools for every model

- **MCP servers in one place.** Connect web search, documentation, memory, code execution or media tools once, then choose which persona may use which tool. Other programs can use the same tools through the router.
- **Pictures, sound, video and 3D** as tracked jobs, with the results as links in the chat.
- **Agents as tools or as models**, with loop protection.

### Knows what works

- **Your own benchmarks and evaluations**: coding, tool use, long context, summaries, instruction following, writing and more, run against your own models. A ladder shows where a local model is good enough.
- **Performance history** per model: writing speed, time until the first word, cache use, and an advisor that names likely problems.
- **Training data from your own work**, if you switch it on: captured, cleaned of secrets, checked, and kept on your own disks.

### Looks after itself

- **Updates from its own page**, from signed releases, with a copy first and a way back.
- **Alerts on your phone** through your own [ntfy](https://ntfy.sh), by e-mail or to any web address, and a daily digest.
- **Every machine's disk on one page**: what takes the room, how fast it grows and when it will be full.
- **A secret store** (AES-256-GCM, opened with your passphrase), backups in one encrypted file, separate keys per program, and user accounts if you want them.
- **A chat that runs the router.** Say what you want changed. It shows a card, and you confirm.

## The dashboard

The map shows who is asking, which persona and model answer, and which tools they use, while it happens. Move, resize or hide any panel, save your own layouts, or put it on a wall screen. There are six styles, four of them in light and dark:

| | |
|---|---|
| ![Night City style](docs/images/style-night-city.webp) **Night City** | ![Reactor style](docs/images/style-reactor.webp) **Reactor** |
| ![Metro style](docs/images/style-metro.webp) **Metro** | ![Terminal style](docs/images/style-terminal.webp) **Terminal** |
| ![Glass style, dark](docs/images/style-glass-dark.webp) **Glass, dark** | ![Glass style, light](docs/images/style-glass-light.webp) **Glass, light** |

A click leads deeper:

**Journey** follows one request from question to answer: waiting, reading, writing, and every tool on the way.

![One request on a time axis](docs/images/journey.webp)

**Engines** shows each model's speed, seats and memory, now and over time.

![Speed dials and a speed graph](docs/images/engines.webp)

**Tools** shows every tool server by the hour, who called it and what failed.

![Tool calls by the hour](docs/images/tools.webp)

**Storage** shows every machine's disk and warns before one is full.

![Disks of the router, a workstation and the slots](docs/images/storage.webp)

**Performance** keeps the history of every call.

![Speed and waiting time over a day](docs/images/performance.webp)

It works on a phone too:

<p>
  <img src="docs/images/phone-dashboard.webp" width="270" alt="The dashboard on a phone">
  <img src="docs/images/phone-night-city.webp" width="270" alt="The Night City style on a phone">
  <img src="docs/images/phone-storage.webp" width="270" alt="The storage page on a phone">
</p>

More: [docs/DASHBOARD.md](docs/DASHBOARD.md)

## The software factory

The **coordinator** works through a queue of approved tasks ("sprints"). A model saying "done" never counts as done:

1. A fresh coding session (Kilo or OpenCode) writes the change.
2. The project's own checks run on the committed code. For Roblox games that includes a real play test in Roblox Studio.
3. A second model reviews exactly that commit, with pictures where the look matters.
4. Problems go back for repair, within limits on attempts, time and usage.
5. Where the project asks for it, a person approves. Then the next task starts.

Around it:

- **Several tasks at once**, each in its own folder and branch, tested again before they are merged.
- **A Lead** that looks into stuck tasks and repairs them, so fewer stops reach you.
- **Slots**: extra machines or containers with their own Roblox Studio, for tests that run side by side.
- **A control center** with live transcripts, questions, approvals and instructions, and an **Automation page** with every setting, the queue as a board and an operator chat.
- **A starter kit for new Roblox games**, and support for other kinds of projects.
- **The Foundry Client** for Windows and Linux installs the workstation's parts, keeps them running and updates them.

Start with [docs/COORDINATOR.md](docs/COORDINATOR.md), [docs/CONTROL_CENTER.md](docs/CONTROL_CENTER.md) and [docs/ROBLOX_KIT.md](docs/ROBLOX_KIT.md).

## How it fits together

```mermaid
flowchart LR
  A["Chat apps<br/>Open WebUI, AnythingLLM"] --> R
  B["Coding tools<br/>Kilo, Cline, OpenCode"] --> R
  C["Coordinator<br/>the software factory"] --> R
  R["<b>Foundry Router</b><br/>personas, queue, safeguards,<br/>dashboard"]
  R --> L["Your graphics cards<br/>Ollama, llama.cpp, vLLM"]
  R --> S["Your subscriptions<br/>Claude, ChatGPT"]
  R --> P["Paid per use, optional<br/>OpenRouter, Anthropic API"]
  R --> T["Tools (MCP)<br/>search, docs, memory, media"]
```

The router is one service with SQLite databases, in one Docker container. The models run on their own servers.

## Install

You need a Linux machine that stays on (a mini PC, a VM, a Proxmox container or a NAS), with 2 CPU cores, 2 GB of memory and 10 GB of disk. On Debian or Ubuntu the installer adds Docker itself. As root:

```bash
V=$(curl -fsSLI -o /dev/null -w '%{url_effective}' https://github.com/Vipast82/foundry-router/releases/latest | sed 's|.*/||')
curl -fsSLO "https://raw.githubusercontent.com/Vipast82/foundry-router/$V/install/router.sh"
bash router.sh
```

Then open `http://<router>:11435/ui`. A setup wizard adds your model servers, personas and limits.

| To set up | Read |
|---|---|
| the router, backups, moving it to another machine | [INSTALL_ROUTER.md](docs/INSTALL_ROUTER.md) |
| updates from the page | [ROUTER_UPDATE.md](docs/ROUTER_UPDATE.md) |
| a workstation for the coordinator | [INSTALL_WORKSTATION.md](docs/INSTALL_WORKSTATION.md) |
| Roblox Studio slots | [INSTALL_SLOTS.md](docs/INSTALL_SLOTS.md) |

<details>
<summary>By hand with Docker Compose</summary>

```bash
git clone https://github.com/Vipast82/foundry-router.git && cd foundry-router
cp .env.example .env
mkdir -p config data            # before the first start, so that they do not belong to root
cp config.example.yaml config/config.yaml
# edit config/config.yaml: your model servers
docker compose up -d --build
```

The container runs as user 1000. If you made the folders as root: `chown -R 1000:1000 config data`. Everything you set lives in `config` and `data`, never in the image. Keys belong in `.env`; `config.yaml` refers to them as `${NAME}`. Saving a setting on the page writes `config.yaml` anew, without its comments.

</details>

## Connect your programs

| Program | Setting |
|---|---|
| Open WebUI, AnythingLLM | Ollama address `http://<router>:11435`, model `Foundry-Chat` |
| Cline, Kilo Code | Ollama or OpenAI-compatible, model `Foundry-Coding` |
| Anything that speaks OpenAI | `http://<router>:11435/v1` |
| Anything that speaks Anthropic | `http://<router>:11435` (it answers `/v1/messages`) |
| Programs that use MCP tools | `http://<router>:11435/mcp/` |

The model list shows the personas. A program may also ask for a server's model by its own name, past the personas.

Give each program its own key under **Access → Clients & Keys**. The page then shows the exact steps for that program. Details: [COMPATIBILITY.md](docs/COMPATIBILITY.md), [CLIENT_COMPAT.md](docs/CLIENT_COMPAT.md), [KILO.md](docs/KILO.md), [CLINE.md](docs/CLINE.md), [OPENCODE.md](docs/OPENCODE.md).

## Safety

> [!WARNING]
> **Foundry Router is made for a private network. Do not put its port on the internet.**
> The page is open to everyone on your network until you set an admin key and turn on *protect the web UI* (Access → Clients & Keys, or the setup wizard). Do that first.

- Keys are stored as hashes, and secrets are encrypted. Provider keys never appear in the page again after you typed them.
- Releases are signed. The installers and the updater check the signature before they change anything ([RELEASE_SIGNING.md](docs/RELEASE_SIGNING.md)).
- If the machine also has an address on the internet, bind the port to its home address in `docker-compose.yml`.

## Documentation

| Topic | |
|---|---|
| Every part and every tab | [OVERVIEW.md](docs/OVERVIEW.md) |
| Running it day to day | [OPERATIONS.md](docs/OPERATIONS.md) |
| Projects that are not games: a Python tool, or commands you name | [OTHER_PROJECTS.md](docs/OTHER_PROJECTS.md) |
| The Owner: tools for an agent, and the one that watches | [OWNER.md](docs/OWNER.md), [OWNER_WATCH.md](docs/OWNER_WATCH.md) |
| Program keys and rights | [CLIENTS.md](docs/CLIENTS.md) |
| Usage safeguards and prompt caching | [USAGE_GUARD.md](docs/USAGE_GUARD.md), [PROMPT_CACHE.md](docs/PROMPT_CACHE.md) |
| Budgets, queue and lanes | [BUDGETS.md](docs/BUDGETS.md), [QUEUE_AND_LANES.md](docs/QUEUE_AND_LANES.md) |
| llama.cpp and vLLM | [LLAMACPP_VLLM.md](docs/LLAMACPP_VLLM.md) |
| Agents, media, turn assist | [AGENTS.md](docs/AGENTS.md), [MEDIA.md](docs/MEDIA.md), [TURN_ASSIST.md](docs/TURN_ASSIST.md) |
| Secrets, storage | [SECRETS_STORE.md](docs/SECRETS_STORE.md), [STORAGE.md](docs/STORAGE.md) |
| Training data | [TRAINING_DATA.md](docs/TRAINING_DATA.md), [CLEANING_COUNT.md](docs/CLEANING_COUNT.md) |
| What changed in each release | [RELEASE_NOTES.md](docs/RELEASE_NOTES.md) |

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
export FOUNDRY_CONFIG=./config/config.yaml FOUNDRY_DATA_DIR=./data
python -m foundry_router
pytest
```

The tests need no network and no graphics card, and run in parallel. `pytest -n 4` sets the number of workers, `pytest -n 0` runs in one process. Conventions: [docs/CONVENTIONS.md](docs/CONVENTIONS.md).

This project is written by AI models and directed by a person.

## License

MIT, see [LICENSE](LICENSE).
