--!nonstrict
-- SampleService_check.lua — the kit's sample Studio check (tests/RegressionIndex.lua row
-- "SampleService"). It drives the REAL booted SampleService in a running server.
--
-- Mounts: the tests/checks/ folder mount (ServerScriptService.Checks.SampleService_check).
-- Run order (a solo playtest is running; the boot gate ran first):
--   1. SERVER bump()             4 PASS lines
--   2. SERVER negativeControl()  MUST print one FAIL (proves the check can fail)
-- It uses a fake player key (a negative UserId no real player has) and clears it at the end, so
-- no player data is touched.
local RunService = game:GetService("RunService")

local M = {}

-- Every PASS line a green run prints; expectPass in tests/RegressionIndex.lua is their number.
M.EXPECTS = {
    "SampleService c1 bump(3) from 0 gives 3",
    "SampleService c2 bump(0) is refused and changes nothing",
    "SampleService c3 the total is capped",
    "SampleService c4 reset clears the counter",
}

local FAKE = { UserId = -424242 }

local function check(out, name, ok, why)
    local line = (ok and "PASS: " or "FAIL: ") .. name .. (ok and "" or (" — " .. tostring(why)))
    table.insert(out, line)
    return line
end

local function service()
    local Services = game:GetService("ServerScriptService"):WaitForChild("Server"):WaitForChild("Services")
    return require(Services:WaitForChild("SampleService"))
end

function M.bump()
    local out = {}
    if not RunService:IsServer() then
        check(out, "SampleService c0 runs in the server VM", false, "not the server")
        return table.concat(out, "\n")
    end
    local svc = service()
    svc:Reset(FAKE)
    local total = svc:Bump(FAKE, 3)
    check(out, "SampleService c1 bump(3) from 0 gives 3", total == 3, tostring(total))
    local bad, reason = svc:Bump(FAKE, 0)
    check(
        out,
        "SampleService c2 bump(0) is refused and changes nothing",
        bad == nil and reason == "out_of_range" and svc:Get(FAKE) == 3,
        tostring(reason) .. " total=" .. tostring(svc:Get(FAKE))
    )
    for _ = 1, 10 do
        svc:Bump(FAKE, svc.MAX_STEP)
    end
    check(out, "SampleService c3 the total is capped", svc:Get(FAKE) == svc.MAX_TOTAL, tostring(svc:Get(FAKE)))
    svc:Reset(FAKE)
    check(out, "SampleService c4 reset clears the counter", svc:Get(FAKE) == 0, tostring(svc:Get(FAKE)))
    return table.concat(out, "\n")
end

function M.negativeControl()
    local out = {}
    local svc = service()
    svc:Reset(FAKE)
    local total = svc:Bump(FAKE, 2)
    svc:Reset(FAKE)
    check(out, "SampleService NEGATIVE CONTROL (must FAIL): bump(2) from 0 gives 3", total == 3, "got " .. tostring(total))
    return table.concat(out, "\n")
end

return M
