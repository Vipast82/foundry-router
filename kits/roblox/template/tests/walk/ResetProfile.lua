-- ResetProfile.lua: empties the Studio test player's saved entries, so the player walk starts as
-- a new player (project setting player_walk_reset). The walk runs this file's source in Studio's
-- Edit mode before each play session; it is not a check and nothing requires it.
--
-- It clears every store of Config/Environment.Stores, only under its "_studio" name, with the key
-- StoreKeys gives it. A new store needs a row in those tables and nothing here. It never touches a
-- _test or a live store. The answer must start with PROFILE EMPTY.

local DataStoreService = game:GetService("DataStoreService")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local StudioService = game:GetService("StudioService")

local Shared = ReplicatedStorage:WaitForChild("Shared")
local EnvConfig = require(Shared.Config.Environment)
local Environment = require(Shared.Util.Environment)

local userId = StudioService:GetUserId()
if userId <= 0 then
    return "PROFILE EMPTY: Studio is not signed in, so nothing was saved"
end

local cleared = 0
for name in EnvConfig.Stores do
    local kind = EnvConfig.StoreKinds[name]
    local format = EnvConfig.StoreKeys[name]
    local store = Environment.storeName(name, "studio", EnvConfig)
    if store:sub(-7) ~= "_studio" then
        return "PROFILE NOT EMPTY: " .. store .. " is no Studio store"
    end
    if kind == "memory" then
        continue -- its items expire by themselves
    end
    if type(format) ~= "string" then
        return "PROFILE NOT EMPTY: Config/Environment.StoreKeys has no row for " .. name
    end
    if not format:find("{UserId}", 1, true) then
        -- one entry for all players: it is not this player's to clear
        return "PROFILE NOT EMPTY: Config/Environment.StoreKeys names no {UserId} for " .. name
    end
    local key = format:gsub("{UserId}", tostring(userId))
    local ok, err = pcall(function()
        local ds = if kind == "ordered"
            then DataStoreService:GetOrderedDataStore(store)
            else DataStoreService:GetDataStore(store)
        ds:RemoveAsync(key)
    end)
    if not ok then
        local why = tostring(err)
        -- without API access no Studio session saves anything
        if why:find("API", 1, true) and why:lower():find("studio", 1, true) then
            return "PROFILE EMPTY: Studio has no access to the data stores"
        end
        return "PROFILE NOT EMPTY: " .. store .. ": " .. why
    end
    cleared += 1
end
return ("PROFILE EMPTY: %d store(s) cleared"):format(cleared)
