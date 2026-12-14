--!nonstrict
-- Runtime.server.lua — the single Script in the project (docs/ARCHITECTURE.md).
--
-- Boot sequence (in this order, in this file):
--   1. Net: materialize ReplicatedStorage.Remotes from Net/Remotes.lua.
--      Doing this BEFORE any service lets services' Init/Start connect
--      remote handlers without racing client WaitForChild.
--   2. ServiceLoader: require/sort/init/start every server service and own
--      the single Heartbeat connection.
--
-- This file is the ONLY place in the project that touches ServiceLoader and
-- Net on the server side — services reach each other via self.Services and
-- remotes via Net, not through Runtime.

local ReplicatedStorage = game:GetService("ReplicatedStorage")
local Shared = ReplicatedStorage:WaitForChild("Shared")

-- Requiring Net on the server is what materializes the Remotes folder (side
-- effect). It is required for that effect, not for a return value.
require(Shared:WaitForChild("Net"):WaitForChild("Net"))

-- The environment line (live / test / studio) for the server log.
do
    local ok, err = pcall(function()
        local EnvConfig = require(Shared:WaitForChild("Config"):WaitForChild("Environment"))
        local Environment = require(Shared:WaitForChild("Util"):WaitForChild("Environment"))
        local info = {
            isStudio = game:GetService("RunService"):IsStudio(),
            gameId = game.GameId,
            placeId = game.PlaceId,
        }
        local env, reason = Environment.resolve(info, EnvConfig)
        print(Environment.describe(env, reason, info, EnvConfig))
        for _, problem in Environment.validate(EnvConfig) do
            warn("[Environment] config: " .. problem)
        end
    end)
    if not ok then
        warn("[Environment] resolve failed: " .. tostring(err))
    end
end

local ServiceLoader = require(script.Parent:WaitForChild("ServiceLoader"))
ServiceLoader:Boot()
