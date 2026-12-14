--!nonstrict
-- Net.lua — the single accessor for every remote (docs/ARCHITECTURE.md §4).
--
-- Server: requires Remotes.lua, creates ReplicatedStorage.Remotes, and
-- materializes each declared remote exactly once.
-- Client: WaitForChilds the folder and each declared remote.
--
-- API:
--   Net.Event(name)    -> RemoteEvent   (errors if name is not declared)
--   Net.Function(name) -> RemoteFunction (errors if name is not declared)
--
-- Net.lua is the ONLY place Instance.new("RemoteEvent"/"RemoteFunction")
-- may appear in the project (ARCHITECTURE.md §9).

local ReplicatedStorage = game:GetService("ReplicatedStorage")
local Remotes = require(script.Parent:WaitForChild("Remotes"))

local FOLDER_NAME = "Remotes"

-- Declared-name lookup tables, so Event/Function can error on undeclared
-- names without ever reaching the DataModel.
local declaredEvent, declaredFunction = {}, {}
for _, name in ipairs(Remotes.Event or {}) do
    declaredEvent[name] = true
end
for _, name in ipairs(Remotes.Function or {}) do
    declaredFunction[name] = true
end

local RunService = game:GetService("RunService")
local folder = ReplicatedStorage:FindFirstChild(FOLDER_NAME)
local isServer = RunService:IsServer()

if isServer then
    if not folder then
        folder = Instance.new("Folder")
        folder.Name = FOLDER_NAME
        folder.Parent = ReplicatedStorage
    end
    for _, name in ipairs(Remotes.Event or {}) do
        if not folder:FindFirstChild(name) then
            local remote = Instance.new("RemoteEvent")
            remote.Name = name
            remote.Parent = folder
        end
    end
    for _, name in ipairs(Remotes.Function or {}) do
        if not folder:FindFirstChild(name) then
            local remote = Instance.new("RemoteFunction")
            remote.Name = name
            remote.Parent = folder
        end
    end
else
    -- The server materialized the folder at boot (see above), so this wait is
    -- bounded by replication. Never add environment gates here: a published
    -- server's client must always block until the folder arrives.
    folder = ReplicatedStorage:WaitForChild(FOLDER_NAME)
end

local Net = {}

-- UX-1a: a client whose folder replicated before one remote did waits (Config/Net.ClientRemoteWaitSeconds)
-- instead of erroring at once. The server path is unchanged: it created every remote above.
local function findRemote(name)
    local remote = folder:FindFirstChild(name)
    if remote or isServer then
        return remote
    end
    local cfg = script.Parent.Parent:FindFirstChild("Config")
    local netCfg = cfg and cfg:FindFirstChild("Net")
    local seconds = netCfg and require(netCfg).ClientRemoteWaitSeconds
    return folder:WaitForChild(name, type(seconds) == "number" and seconds or 10)
end

function Net.Event(name)
    if not declaredEvent[name] then
        error("Net.Event(\"" .. tostring(name) .. "\") — remote not declared in Net/Remotes.lua (Event)", 2)
    end
    local remote = findRemote(name)
    if not remote then
        error(
            "Net.Event(\"" .. tostring(name) .. "\") — declared but instance missing from ReplicatedStorage.Remotes",
            2
        )
    end
    return remote
end

function Net.Function(name)
    if not declaredFunction[name] then
        error("Net.Function(\"" .. tostring(name) .. "\") — remote not declared in Net/Remotes.lua (Function)", 2)
    end
    local remote = findRemote(name)
    if not remote then
        error(
            "Net.Function(\""
                .. tostring(name)
                .. "\") — declared but instance missing from ReplicatedStorage.Remotes",
            2
        )
    end
    return remote
end

return Net
