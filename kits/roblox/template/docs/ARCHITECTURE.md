# {{GAME_NAME}} — Architecture Contract

**Every sprint conforms to this document.** A model building sprint 34 must produce code that fits code from sprint 6 without having read sprint 6. This is the kit's skeleton: sections marked *(game)* are for the game to fill in as its design settles. Change a pattern only through a sprint that says so.

---

## 1. Repository layout

```
<repo root>
├── AGENT_RULES.md                   kit core rules (reference)
├── game.toml                        the game's identity: name, ids, env prefix, Studio sync, ports
├── default.project.json             project map: files -> instances (every game, Rojo or not)
├── release.project.json             the same map without test code (release builds)
├── rokit.toml  wally.toml  selene.toml  stylua.toml  .gitignore  .gitattributes
├── docs/
│   ├── ARCHITECTURE.md              this file
│   ├── MASTER_ORDER.md              the one sprint order
│   ├── STUDIO_SYNC.md               how code reaches Studio (rojo, mcp_push, manual)
│   ├── rules/                       SESSION_CORE.md, FAST_LANE_RULES.md, GAME_RULES.md
│   ├── playbooks/                   patterns and templates
│   ├── runbooks/                    TEST experience, update, rollback, restore, live switches, kit upgrade
│   ├── progress/                    STATE.md, plans, summaries, evidence logs
│   ├── memory/                      project memory (the coordinator's)
│   └── evidence/                    committed screenshots and reports
├── tools/                           gate, guard, hooks, capture, release, cloud tools
├── tests/
│   ├── GateRunner.lua  GateData.lua  RegressionIndex.lua
│   ├── checks/                      Studio checks, one per sprint (<ID>_check.lua)
│   ├── lib/                         Studio test helpers (story and layout harnesses)
│   └── lune/                        headless specs: run.luau, lib/, specs/, negative/
└── src/
    ├── first/                       -> ReplicatedFirst
    ├── shared/                      -> ReplicatedStorage.Shared
    │   ├── Config/                  --!strict, PURE DATA (GameConfig.lua, Environment.lua, ...)
    │   ├── Net/                     Net.lua (remote accessor), Remotes.lua (every remote)
    │   └── Util/                    Signal, Trove, Timer, TableUtil, Rng, Environment
    ├── server/                      -> ServerScriptService.Server
    │   ├── Runtime.server.lua       the ONLY Script; bootstraps everything
    │   ├── ServiceLoader.lua
    │   └── Services/<Name>Service.lua
    └── client/                      -> StarterPlayer.StarterPlayerScripts.Client
        ├── Runtime.client.lua       the ONLY LocalScript
        ├── ControllerLoader.lua
        └── Controllers/<Name>Controller.lua
```

**Hard rules:** exactly one `Script` (`Runtime.server.lua`) and exactly one `LocalScript` (`Runtime.client.lua`) in the whole project. Everything else is a ModuleScript. This makes load order deterministic.

---

## 2. Project map (`default.project.json`)

`default.project.json` maps files to instances. It is kept in every game, whatever the Studio sync mode: the Rojo serve, the MCP push, the Lune loader, `GateRunner` and `tools/gate.ps1` all read it.

| Instance | Path |
|---|---|
| `ReplicatedStorage.Shared` | `src/shared` |
| `ReplicatedStorage.TestLib` | `tests/lib` |
| `ReplicatedStorage.Assets` | `assets/roblox` |
| `ReplicatedStorage.Packages` | `Packages` (Wally output) |
| `ServerScriptService.Server` | `src/server` |
| `ServerScriptService.Checks`, `.GateRunner`, `.RegressionIndex` | `tests/checks`, `tests/GateRunner.lua`, `tests/RegressionIndex.lua` |
| `StarterPlayer.StarterPlayerScripts.Client` | `src/client` |
| `StarterPlayer.StarterPlayerScripts.Checks` | `tests/checks` |
| `ReplicatedFirst` | `src/first` |

`release.project.json` is the same tree without the test mounts. It is what a release build uses (`tools/release/check_build.luau`).

*(game)* Where models and maps live: in the Rojo tree (`assets/roblox/*.rbxm`) or in the place. A game without Rojo keeps models in the place (`docs/STUDIO_SYNC.md`).

---

## 3. Service pattern (server)

Every server service is a ModuleScript in `src/server/Services/` returning this shape (`src/server/Services/SampleService.lua` is the working example):

```lua
--!nonstrict
local ExampleService = {}
ExampleService.Name = "ExampleService"
ExampleService.Priority = 50          -- lower Init()s first; default 50

-- Populated by ServiceLoader before Init runs.
ExampleService.Services = nil

function ExampleService:Init()
    -- Create state. Read config. Do NOT call other services here.
end

function ExampleService:Start()
    -- Connect events. Call other services via self.Services.OtherService.
end

-- Optional. ServiceLoader drives this from a single Heartbeat connection.
function ExampleService:Update(dt) end

return ExampleService
```

- **`Init()` on all services, then `Start()` on all services.** Never call another service from `Init()` — it may not exist yet. Never yield in `Init()`.
- Services reach each other only through `self.Services.<Name>`. No direct `require` of one service from another. This keeps the dependency graph flat and prevents circular requires.
- Exactly one `Heartbeat` connection exists in the whole game, owned by `ServiceLoader`. Services that need per-frame work implement `Update(dt)`.
- The loaders publish `LoadedCount`, `HeartbeatCount` and `ErrorCount` attributes and print the boot lines the gate reads (AGENT_RULES §21). The expected counts live in `tests/GateData.lua` `EXPECTED_BOOT`: a sprint that adds a service or controller updates them.

Client controllers use the same pattern in `src/client/Controllers/`, loaded by `ControllerLoader`, reaching each other via `self.Controllers.<Name>`.

---

## 4. Net pattern

All remotes are **declared** in `src/shared/Net/Remotes.lua` and **accessed** through `Net.lua`. Nobody calls `Instance.new("RemoteEvent")` anywhere else.

```lua
-- Remotes.lua
return {
    Event = { "ScoreChanged", "AbilityRequest" },
    Function = { "RequestBuyItem" },
}
```

```lua
-- server
local Net = require(Shared.Net.Net)
Net.Event("ScoreChanged"):FireClient(player, newScore)

-- client
Net.Event("AbilityRequest"):FireServer(slotIndex, aimCFrame)
```

Adding a remote means adding one string to `Remotes.lua` — and listing it in your sprint summary.

**Every server-side remote handler validates its arguments.** Type-check, range-check, rate-limit, and confirm the player is allowed to do the thing before any change.

---

## 5. Config pattern

Config modules are pure data. No `require` except shared types. No functions. No `game:GetService`. They must be safe to read from either side.

```lua
--!strict
local Example = {
    MinRequestInterval = 0.25, -- seconds between client requests
    Reward = 10,               -- TODO(design): first-pass value
}
return Example
```

**No magic numbers in gameplay code.** If a service needs a number that a designer might ever retune, it lives here.

`src/shared/Config/GameConfig.lua` holds the game's identity for in-place Luau (the same ids as `game.toml`; Luau cannot read files). `src/shared/Config/Environment.lua` uses it to tell Studio, TEST and LIVE apart. Keep `GameConfig.lua` and `game.toml` in step.

---

## 6. Entity pattern *(game)*

Gameplay entities are **plain Lua tables owned by a service**, not OOP inheritance chains and not scripts inside models.

- The `Model` in Workspace is a **view**. It has no scripts in it. It gets a `CollectionService` tag and an attribute mirror of display state only.
- Server logic never reads state off the model. State lives in the table.
- Remotes reference entities by a numeric id, never by Instance.

---

## 7. Test harness convention

- **Lune specs** (`tests/lune/specs/<Name>.spec.luau`) test pure modules headless in seconds. `tests/lune/specs/SampleService.spec.luau` is the template. Every spec has a negative partner in `tests/lune/negative/` that must FAIL.
- **Studio checks** (`tests/checks/<ID>_check.lua`) print one `PASS:` / `FAIL: … — reason` line per acceptance criterion and carry a negative control. `tests/checks/SampleService_check.lua` and `docs/playbooks/templates/check_template.lua` are the templates.
- **Regression index** (`tests/RegressionIndex.lua`): one row per check, with its pinned expectation. `tools/gate.ps1` and `GateRunner.run` take their CALL lists from it.

Tests are independent in code: no check depends on another check running first.

---

## 8. Naming conventions

| Thing | Convention | Example |
|---|---|---|
| Modules / services | PascalCase, suffixed | `ScoreService.lua` |
| Functions & methods | PascalCase | `function Svc:AddScore(player, n)` |
| Private methods | leading underscore | `function Svc:_resolveHit(id)` |
| Locals & params | camelCase | `local activePlayers` |
| Config keys | PascalCase | `Example.MinRequestInterval` |
| Constants | SCREAMING_SNAKE | `MAX_PLAYERS` |
| Remotes | PascalCase verb-ish | `RequestBuyItem` |
| CollectionService tags | PascalCase | `"Pickup"` |

Display names are strings in config, never code identifiers. This keeps the code searchable and the text layer swappable.

---

## 9. Forbidden patterns

- `require` of one service from another (use `self.Services`)
- A second `Script` or `LocalScript` anywhere
- Scripts parented inside models
- `while true do task.wait() end` loops (use `Update(dt)`)
- `Instance.new("RemoteEvent")` outside `Net.lua`
- `_G` or `shared` for cross-module state
- Client-authored damage, currency, or position-of-record
- Hardcoded gameplay numbers outside `Config/`
- `wait()` (deprecated — use `task.wait()`)
- Deep OOP inheritance for entities
- Yielding inside `Init()`

---

## 10. Persistence boundary *(game)*

Write down here what is saved per player and what dies with the server, and which one service owns the saves. Until a sprint adds persistence, nothing is saved. Save-store names get a suffix outside LIVE (`docs/runbooks/TEST_EXPERIENCE.md`), so tests never touch live saves.
