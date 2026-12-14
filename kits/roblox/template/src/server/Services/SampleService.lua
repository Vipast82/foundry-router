--!nonstrict
-- SampleService.lua — the kit's sample service, so the gate is green on day one. Replace or
-- delete it when the game has its first real service, and in the same commit update
-- tests/GateData.lua (EXPECTED_BOOT.server), tests/lune/specs/SampleService.spec.luau,
-- tests/checks/SampleService_check.lua and its tests/RegressionIndex.lua row.
--
-- It keeps a small counter per player. Bump(player, amount) adds a whole number from 1 to
-- MAX_STEP and caps the total at MAX_TOTAL; anything else is refused with a reason and changes
-- nothing. The counter is dropped when the player leaves. No remote, no saved data.
local Players = game:GetService("Players")

local SampleService = {}
SampleService.Priority = 50
SampleService.MAX_STEP = 5
SampleService.MAX_TOTAL = 20

local function keyOf(player): number?
    if type(player) ~= "table" and typeof(player) ~= "Instance" then
        return nil
    end
    local ok, id = pcall(function()
        return player.UserId
    end)
    if ok and type(id) == "number" then
        return id
    end
    return nil
end

function SampleService:Init()
    self._counts = {}
end

function SampleService:Start()
    Players.PlayerRemoving:Connect(function(player)
        self:Reset(player)
    end)
end

-- Returns the new total, or nil and a reason: "no_player", "not_whole", "out_of_range".
function SampleService:Bump(player, amount)
    local key = keyOf(player)
    if key == nil then
        return nil, "no_player"
    end
    if type(amount) ~= "number" or amount ~= amount or amount % 1 ~= 0 then
        return nil, "not_whole"
    end
    if amount < 1 or amount > self.MAX_STEP then
        return nil, "out_of_range"
    end
    local total = math.min((self._counts[key] or 0) + amount, self.MAX_TOTAL)
    self._counts[key] = total
    return total, nil
end

function SampleService:Get(player): number
    local key = keyOf(player)
    return key and self._counts[key] or 0
end

function SampleService:Reset(player)
    local key = keyOf(player)
    if key then
        self._counts[key] = nil
    end
end

return SampleService
