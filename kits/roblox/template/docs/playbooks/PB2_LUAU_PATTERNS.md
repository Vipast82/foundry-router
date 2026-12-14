# PB2 — Luau patterns for this repo (copy, then fill)

> Before using any Roblox API in these patterns for something new, check it with the Studio `skill` / `http_get` tools or a Roblox docs MCP (AGENT_RULES §27). These skeletons show this repo's structure; the docs are the authority on Roblox behaviour.

All snippets follow `docs/ARCHITECTURE.md` (§3 service, §4 net, §5 config, §7 tests, §9 forbidden). Kit modules used here: `Shared.Util.Signal` (`Signal.new / :Connect / :Once / :Fire / :Destroy`), `Shared.Net.Net` (`Net.Event(name)`, `Net.Function(name)`), `Shared.Util.Rng` (`Rng.New(seed)`, `:Int`, `:Float`, `:Pick`, `:Chance`), `Shared.Util.Trove` (`Trove.new / :Add / :Connect / :Clean`), `Shared.Util.Timer` (`Timer.New(seconds, onExpire)`, `:Step(dt)`). `src/server/Services/SampleService.lua` is a working service. For anything else, search `docs/memory/CONVENTIONS.md` ("API surface: <area>") first.

## A. New server service (`src/server/Services/<Name>Service.lua`)
```lua
--!nonstrict
-- <Name>Service — <one line: what it owns>. Sprint <ID>. Server-authoritative.
local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local Shared = ReplicatedStorage:WaitForChild("Shared")
local Net = require(Shared.Net.Net)
local Signal = require(Shared.Util.Signal)
local Cfg = require(Shared.Config.<Name>)   -- all numbers live here

local <Name>Service = {}
<Name>Service.Name = "<Name>Service"
<Name>Service.Priority = 60                 -- after the services it reads in Start()
<Name>Service.Services = nil                -- filled by ServiceLoader
<Name>Service.Changed = Signal.new()        -- server-side consumers + tests

local state = {}                            -- [player] = {...}
local lastRequest = {}                      -- [player] = os.clock() (rate limit)

local function validNumber(v, lo, hi)
    return type(v) == "number" and v == v and v >= lo and v <= hi   -- v == v rejects NaN
end

function <Name>Service:Init()
    -- state + config only. NEVER call another service here, never yield.
end

function <Name>Service:Start()
    Net.Function("Request<Thing>").OnServerInvoke = function(player, arg)
        local now = os.clock()
        if lastRequest[player] and now - lastRequest[player] < Cfg.MinRequestInterval then
            return { success = false, reason = "RateLimited" }
        end
        lastRequest[player] = now
        if not validNumber(arg, 1, Cfg.MaxArg) then
            return { success = false, reason = "BadArgs" }
        end
        -- entitlement check (owns it? right phase? alive?) before ANY change
        -- change through the owning service, then broadcast
        <Name>Service.Changed:Fire(player)
        return { success = true }
    end
    Players.PlayerRemoving:Connect(function(player)
        state[player] = nil
        lastRequest[player] = nil
    end)
end

-- Optional per-frame work (ServiceLoader's single Heartbeat calls this):
-- function <Name>Service:Update(dt) end

-- ---- test seams (suffix ForTest, never reachable from a remote) ----
function <Name>Service:ResetForTest() table.clear(state); table.clear(lastRequest) end

return <Name>Service
```
Checklist: add the remote name to `src/shared/Net/Remotes.lua` (`Event` or `Function` list); the new service changes the boot count, so the plan lists `tests/GateData.lua` (`EXPECTED_BOOT`).

## B. New client controller (`src/client/Controllers/<Name>Controller.lua`)
```lua
--!nonstrict
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local Shared = ReplicatedStorage:WaitForChild("Shared")
local Net = require(Shared:WaitForChild("Net"):WaitForChild("Net"))

local <Name>Controller = {}
<Name>Controller.Name = "<Name>Controller"
<Name>Controller.Priority = 50
<Name>Controller.Controllers = nil   -- filled by ControllerLoader

local mirror = {}                    -- last server truth; tests read this (seam), not remotes

function <Name>Controller:Init() end
function <Name>Controller:Start()
    Net.Event("<Thing>Changed").OnClientEvent:Connect(function(payload)
        if type(payload) ~= "table" then return end
        mirror = payload
        -- update the view only; never decide gameplay here
    end)
end
function <Name>Controller:GetMirrorForTest() return mirror end
return <Name>Controller
```

## C. UI panels
The kit has no UI framework: the game picks one (plain Instances, or React from Wally — `wally.toml` lists it as an option) in its first UI sprint and records the pattern here. Whatever it picks:
- Sizes in scale (or one UIScale), never fixed pixels that break on a phone.
- Every interactive element at or above the touch-target floor; check with `tests/lib/UiLayoutCheck.lua` at the `game.toml` `[gate] devices` sizes.
- All text from config strings, no literals in code (needed for review and localization).
- One entry point per panel (`<Name>Ui:Open()`), called by every button or prompt that opens it.

## D. Config module (`src/shared/Config/<Name>.lua`)
```lua
--!strict
-- <Name> tuning (<ID>). Pure data: no requires except types, no functions, no services.
local <Name> = {
    MinRequestInterval = 0.25, -- seconds between client requests
    Rewards = {
        { Day = 1, Coins = 10 }, -- TODO(design): first-pass value
    },
}
return <Name>
```

## E. Adding a saved player field (only for things the design says to save)
1. One service owns saves (ARCHITECTURE §10). Add the field with its default to the save schema in `src/shared/Config/`; an additive field needs a reconcile step that fills missing keys for existing players, not a migration.
2. Add **one accessor pair** in the owning service (validate, change, return success). Nothing else touches the save library.
3. Tests snapshot and restore that field (`templates/check_template.lua`).

## F. Join snapshot (fixes "a late joiner sees a blank X")
```lua
local function sendSnapshot(player)
    Net.Event("<Thing>Changed"):FireClient(player, buildPayloadFor(player))
end
Players.PlayerAdded:Connect(sendSnapshot)
for _, p in ipairs(Players:GetPlayers()) do task.spawn(sendSnapshot, p) end -- players who beat Start()
```
The client may not have connected yet at PlayerAdded: the controller should also call `Net.Function("Get<Thing>")` once in `Start()` (pull) — push + pull together are race-free.

## G. Per-match state that must reset
```lua
function Svc:Start()
    self.Services.MatchService.PhaseChanged:Connect(function(phase)
        if phase == "Lobby" then table.clear(perMatch) end
    end)
end
```
Count things **when they happen** (event-driven counter), never by reading live world state at match end.

## H. Tests
- Lune spec for a pure module: copy `tests/lune/specs/SampleService.spec.luau`; add a deliberately failing partner in `tests/lune/negative/`.
- Studio check: copy `templates/check_template.lua` to `tests/checks/<ID>_check.lua` (two halves: server and client, each step a function returning its PASS/FAIL lines, a profile fixture with an FNV-1a before/after hash, a negative control step). Add its row to `tests/RegressionIndex.lua`; the folder is already mounted.
