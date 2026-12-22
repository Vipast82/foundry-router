--!nonstrict
-- <ID>_check.lua — <ID> acceptance (the sprint block for <ID>).
-- TEMPLATE (docs/playbooks/templates). Copy to tests/checks/<ID>_check.lua, rename, fill the steps,
-- and add its row to tests/RegressionIndex.lua (file = "checks/<ID>_check").
--
-- Mounts: the tests/checks/ folder mount covers it (ServerScriptService.Checks.<ID>_check and
-- StarterPlayer.StarterPlayerScripts.Checks.<ID>_check); no default.project.json change.
-- Run order (fresh solo playtest; capture the [ServiceLoader]/[ControllerLoader] boot lines FIRST,
-- AGENT_RULES.md boot-line gate):
--   1. SERVER bootCheck()            expected: <N> services / <M> client modules / 0 errors
--   2. SERVER setupFixture(P1)       snapshot + hash + fixture (only if the suite mutates profile data)
--   3. SERVER c1_<criterion>(P1)     one function per acceptance line
--   4. CLIENT client_<criterion>()   assertions through the production module's mirror/seams
--   5. SERVER negativeControl(P1)    MUST print FAIL (proves the check can fail)
--   6. SERVER teardownServer(P1)     LAST: restore snapshot, print before/after hash (must be equal)
local RunService = game:GetService("RunService")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local Shared = ReplicatedStorage:WaitForChild("Shared")
local isServer = RunService:IsServer()

local M = {}

-- Every PASS line a green run prints, written from the acceptance lines BEFORE the first run. The
-- row's expectPass is their number; the gate fails when a run misses one of them.
M.EXPECTS = {
    "boot: <N> server services loaded",
    "C1 <criterion text from the sprint block>",
    "C<n> client shows <thing>",
    "teardown: profile restored byte-identically",
}

local function check(out, name, ok, why)
    local line = (ok and "PASS: " or "FAIL: ") .. name .. (ok and "" or (" — " .. tostring(why)))
    table.insert(out, line)
    return line
end

-- FNV-1a 32 without the `~` operator (selene in this toolchain cannot parse it). Same as GateRunner.
local function fnv1a32(s)
    local h = 2166136261
    for i = 1, #s do
        h = bit32.bxor(h, s:byte(i))
        local lo = h % 65536
        local hi = (h - lo) / 65536
        h = (((hi * 16777619) % 65536) * 65536 + (lo * 16777619) % 4294967296) % 4294967296
    end
    return h
end

if isServer then
    local Services = game:GetService("ServerScriptService"):WaitForChild("Server"):WaitForChild("Services")
    -- the game's player-data service (the kit ships none; delete the profile steps if unused)
    local PDS = require(Services:WaitForChild("PlayerDataService"))
    -- local Svc = require(Services:WaitForChild("<Name>Service"))   -- fresh Server VM only!

    local SNAP_FIELDS = { "<FieldA>", "<FieldB>" } -- exactly the profile fields this suite mutates
    local snapshot = nil

    local function serialize(data)
        local parts = {}
        for _, k in ipairs(SNAP_FIELDS) do
            parts[#parts + 1] = k .. "=" .. game:GetService("HttpService"):JSONEncode(data[k])
        end
        return table.concat(parts, ";")
    end

    function M.bootCheck()
        local out = {}
        -- read the number from tests/GateData.lua (EXPECTED_BOOT.server.loaded), never restate it
        local GateData = require(game:GetService("ServerScriptService"):WaitForChild("GateData"))
        local EXPECTED_SERVICES = GateData.EXPECTED_BOOT.server.loaded
        local n = #Services:GetChildren()
        check(out, "boot: " .. EXPECTED_SERVICES .. " server services loaded", n == EXPECTED_SERVICES, "services=" .. n)
        return table.concat(out, "\n")
    end

    function M.setupFixture(player)
        local out = {}
        local data = PDS:Get(player)
        snapshot = {}
        for _, k in ipairs(SNAP_FIELDS) do
            snapshot[k] = game:GetService("HttpService"):JSONDecode(game:GetService("HttpService"):JSONEncode(data[k]))
        end
        table.insert(out, "SNAPSHOT hash=" .. fnv1a32(serialize(data)))
        -- reset to the known fixture here (below every threshold the suite crosses)
        return table.concat(out, "\n")
    end

    function M.c1_example(player)
        local out = {}
        -- arrange → act through the PRODUCTION path (service method / remote handler) → assert
        check(out, "C1 <criterion text from the sprint block>", false, "not implemented")
        return table.concat(out, "\n")
    end

    function M.negativeControl(player)
        local out = {}
        check(out, "NEGATIVE CONTROL (must FAIL): <deliberately wrong expectation>", false, "expected FAIL")
        return table.concat(out, "\n")
    end

    function M.teardownServer(player)
        local out = {}
        local data = PDS:Get(player)
        local before = snapshot and fnv1a32(serialize(snapshot)) or -1
        if snapshot then
            for _, k in ipairs(SNAP_FIELDS) do
                data[k] = snapshot[k]
            end
        end
        local after = fnv1a32(serialize(data))
        check(out, "teardown: profile restored byte-identically", before == after, before .. " vs " .. after)
        return table.concat(out, "\n")
    end
else
    -- local Ui = require(game:GetService("Players").LocalPlayer.PlayerScripts.Client.UI.<Name>Ui)
    function M.client_example(expected)
        local out = {}
        -- read the production module's mirror/seam (eval bridge cannot receive remotes reliably)
        check(out, "C<n> client shows <thing>", false, "not implemented")
        return table.concat(out, "\n")
    end
end

return M
