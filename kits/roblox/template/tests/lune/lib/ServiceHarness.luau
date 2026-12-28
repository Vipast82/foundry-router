--!nocheck
-- ServiceHarness.luau — load a REAL server service source in Lune with a fake
-- Roblox environment, so a spec can drive its actual code paths (remote handlers, guards) instead of
-- a re-implementation. Nothing here is the engine: every service the module asks for is a stub the
-- spec supplies (or a recording default), and every `require` resolves through `resolve` below.
--
--   local H = ServiceHarness.new(L, opts)
--   local svc = H:load("src/server/Services/SampleService.lua", "SampleService")
--   H.remotes.SampleBump.OnServerInvoke(player, args)   -- the handler the service assigned
--   H:player(userId, opts) -> a fake Player (UserId, DisplayName, Parent, GetJoinData, Kick, ...)
--
-- opts:
--   game        { PrivateServerId, PrivateServerOwnerId, PlaceId, JobId } (engine fields)
--   stubs       { ["ReplicatedStorage/Shared/Net/Net"] = ..., ["<logical path>"] = module } overrides
--   services    { <ServiceName> = stub } injected as svc.Services (siblings)
--   instanceNew function(className) -> a fake instance; when set, `Instance.new` uses it (for
--               example a placeholder model); without it `Instance` errors
--   env         { <global> = value } extra globals for the loaded source (e.g. RaycastParams)
-- Logical paths: ReplicatedStorage/Shared/<...> -> src/shared/<...>.lua(u);
-- ServerScriptService/Server/Util/<X> -> src/server/Util/<X>.lua;
-- ServerScriptService/Server/Services/<X> -> opts.services[X] (a sibling must be injected);
-- ServerScriptService/Server/<Folder>/<X> -> src/server/<Folder>/<X>.lua run under this harness;
-- anything else must be stubbed.
local luau = require("@lune/luau")
local roblox = require("@lune/roblox")

local ServiceHarness = {}
ServiceHarness.__index = ServiceHarness

local function signal()
    local s = { conns = {}, fired = {} }
    function s:Connect(fn)
        local c = { fn = fn, Connected = true }
        c.Disconnect = function(conn)
            conn.Connected = false
        end
        table.insert(self.conns, c)
        return c
    end
    function s:Fire(...)
        table.insert(self.fired, table.pack(...))
        for _, c in table.clone(self.conns) do
            if c.Connected then
                c.fn(...)
            end
        end
    end
    return s
end
ServiceHarness.signal = signal

-- A factory of minimal fake Instances for `opts.instanceNew` (Name / ClassName / Parent
-- bookkeeping, attributes, IsA, GetChildren / GetDescendants / FindFirstChild / FindFirstChildOfClass,
-- Destroy). typeof() of one is "Instance" under the harness. Enough for placeholder models.
function ServiceHarness.fakeInstances()
    local isFake = setmetatable({}, { __mode = "k" })
    local function newInst(className)
        local data = { ClassName = className, Name = className, __instance = true }
        local kids, attrs = {}, {}
        local inst
        inst = setmetatable({}, {
            __index = function(_, k)
                if k == "SetAttribute" then
                    return function(_, name, v)
                        attrs[name] = v
                    end
                elseif k == "GetAttribute" then
                    return function(_, name)
                        return attrs[name]
                    end
                elseif k == "IsA" then
                    return function(_, c)
                        return c == data.ClassName or (c == "BasePart" and data.ClassName == "Part") or c == "Instance"
                    end
                elseif k == "GetChildren" then
                    return function()
                        return table.clone(kids)
                    end
                elseif k == "GetDescendants" then
                    return function()
                        local out = {}
                        local function walk(list)
                            for _, c in list do
                                table.insert(out, c)
                                walk(c:GetChildren())
                            end
                        end
                        walk(kids)
                        return out
                    end
                elseif k == "FindFirstChild" then
                    return function(_, name)
                        for _, c in kids do
                            if c.Name == name then
                                return c
                            end
                        end
                        return nil
                    end
                elseif k == "FindFirstChildOfClass" then
                    return function(_, cls)
                        for _, c in kids do
                            if c.ClassName == cls then
                                return c
                            end
                        end
                        return nil
                    end
                elseif k == "Destroy" then
                    return function(this)
                        this.Parent = nil
                        data.destroyed = true
                    end
                elseif k == "_kids" then
                    return kids
                end
                return data[k]
            end,
            __newindex = function(_, k, v)
                if k == "Parent" then
                    local old = data.Parent
                    if isFake[old] then
                        local i = table.find(old._kids, inst)
                        if i then
                            table.remove(old._kids, i)
                        end
                    end
                    if isFake[v] then
                        table.insert(v._kids, inst)
                    end
                end
                data[k] = v
            end,
        })
        isFake[inst] = true
        rawset(inst, "__instance", true) -- typeof(inst) == "Instance" under the harness
        return inst
    end
    return newInst
end

-- A path proxy: WaitForChild / FindFirstChild / dot access extend the path; Parent trims it.
local NodeMT = {}
local function node(path)
    local name = path:match("([^/]+)$") or path
    return setmetatable({ _path = path, Name = name }, NodeMT)
end
NodeMT.__index = function(self, key)
    if key == "WaitForChild" or key == "FindFirstChild" then
        return function(s, child)
            return node(s._path .. "/" .. child)
        end
    elseif key == "Parent" then
        local parent = self._path:match("^(.*)/[^/]+$")
        return parent and node(parent) or nil
    elseif key == "IsA" then
        return function()
            return false
        end
    elseif key == "GetChildren" then
        return function()
            return {}
        end
    end
    return node(self._path .. "/" .. key)
end
ServiceHarness.node = node

function ServiceHarness.new(L, opts)
    opts = opts or {}
    local self = setmetatable({}, ServiceHarness)
    self.L = L
    self.stubs = opts.stubs or {}
    self.services = opts.services or {}
    self.instanceNew = opts.instanceNew
    self.extraEnv = opts.env -- extra globals for the loaded source (e.g. RaycastParams)
    self.remotes = {}
    self.fired = {} -- remote name -> list of { player?, payload }
    self.calls = {} -- free-form call log a stub can append to
    self.warnings = {}

    -- Net: records every remote the module declares; events record their fires.
    local h = self
    local Net = {}
    function Net.Function(name)
        local r = h.remotes[name] or { kind = "Function", name = name }
        h.remotes[name] = r
        return r
    end
    function Net.Event(name)
        local r = h.remotes[name]
        if r == nil then
            r = { kind = "Event", name = name, OnServerEvent = signal() }
            r.FireClient = function(_, player, ...)
                h.fired[name] = h.fired[name] or {}
                table.insert(h.fired[name], { player = player, args = table.pack(...) })
            end
            r.FireAllClients = function(_, ...)
                h.fired[name] = h.fired[name] or {}
                table.insert(h.fired[name], { player = "all", args = table.pack(...) })
            end
            h.remotes[name] = r
        end
        return r
    end
    self.Net = Net

    self.players = {}
    local Players = {
        PlayerAdded = signal(),
        PlayerRemoving = signal(),
    }
    function Players.GetPlayers()
        return table.clone(h.players)
    end
    function Players.GetPlayerByUserId(_, uid)
        for _, p in h.players do
            if p.UserId == uid then
                return p
            end
        end
        return nil
    end
    self.Players = Players
    self.Workspace = node("Workspace")
    self.TeleportService = {
        TeleportInitFailed = signal(),
        ReserveServerAsync = function()
            error("TeleportService is a stub in Lune (inject SetTeleportForTest)")
        end,
        TeleportAsync = function()
            error("TeleportService is a stub in Lune (inject SetTeleportForTest)")
        end,
    }
    self.RunService = {
        IsStudio = function()
            return true
        end,
        IsServer = function()
            return true
        end,
        Heartbeat = signal(),
    }
    local engine = opts.game or {}
    local svcByName = {
        Players = Players,
        ReplicatedStorage = node("ReplicatedStorage"),
        ServerScriptService = node("ServerScriptService"),
        Workspace = self.Workspace,
        TeleportService = self.TeleportService,
        RunService = self.RunService,
        HttpService = {},
        -- tag calls are recorded no-ops
        CollectionService = {
            AddTag = function(_, inst, tag)
                table.insert(h.calls, { kind = "AddTag", inst = inst, tag = tag })
            end,
            RemoveTag = function() end,
            HasTag = function()
                return false
            end,
            GetTagged = function()
                return {}
            end,
        },
        -- an empty stub: a service may read it at load
        PathfindingService = {},
        -- purchase signals only; a store service wires ProcessReceipt in Start
        MarketplaceService = {
            PromptGamePassPurchaseFinished = signal(),
            PromptProductPurchaseFinished = signal(),
        },
        -- Roblox's BadgeService; AwardBadgeAsync errors so a spec must inject its own award function
        BadgeService = {
            AwardBadgeAsync = function()
                error("ServiceHarness: Roblox BadgeService is a stub (inject an award function)")
            end,
        },
    }
    self.game = setmetatable({
        PrivateServerId = engine.PrivateServerId or "",
        PrivateServerOwnerId = engine.PrivateServerOwnerId or 0,
        PlaceId = engine.PlaceId or 1000,
        JobId = engine.JobId or "job-origin-0001",
        GetService = function(_, name)
            local s = svcByName[name]
            if s == nil then
                error("ServiceHarness: no stub for game:GetService(\"" .. tostring(name) .. "\")", 2)
            end
            return s
        end,
    }, {})
    return self
end

function ServiceHarness:setEngine(fields)
    for k, v in fields do
        rawset(self.game, k, v)
    end
end

function ServiceHarness:resolve(path)
    if self.stubs[path] ~= nil then
        return self.stubs[path]
    end
    if path == "ReplicatedStorage/Shared/Net/Net" then
        return self.Net
    end
    local L = self.L
    local shared = path:match("^ReplicatedStorage/Shared/(.+)$")
    if shared then
        for _, ext in { ".lua", ".luau" } do
            local file = "src/shared/" .. shared .. ext
            if L.exists(file) then
                return L.require(file)
            end
        end
    end
    local util = path:match("^ServerScriptService/Server/Util/(.+)$")
    if util then
        return L.require("src/server/Util/" .. util .. ".lua")
    end
    local sib = path:match("^ServerScriptService/Server/Services/(.+)$")
    if sib and self.services[sib] then
        return self.services[sib]
    end
    -- other server modules (e.g. ServerScriptService/Server/<Folder>/<X>) run under this harness's
    -- environment, once per harness
    local other = not sib and path:match("^ServerScriptService/Server/(.+)$")
    if other then
        local file = "src/server/" .. other .. ".lua"
        if L.exists(file) then
            self._serverMods = self._serverMods or {}
            if self._serverMods[other] == nil then
                self._serverMods[other] = self:_run(file, path)
            end
            return self._serverMods[other]
        end
    end
    error("ServiceHarness: unresolved require " .. path, 2)
end

-- Run `file` under the harness environment with `script` at `scriptPath`; returns its result.
function ServiceHarness:_run(file, scriptPath)
    local h = self
    local env = {
        game = self.game,
        script = node(scriptPath),
        require = function(target)
            if type(target) == "table" and getmetatable(target) == NodeMT then
                return h:resolve(target._path)
            end
            error("ServiceHarness require: not a path node", 2)
        end,
        warn = function(...)
            table.insert(h.warnings, table.concat({ ... }, " "))
        end,
        typeof = function(v)
            if type(v) == "table" and rawget(v, "__instance") then
                return "Instance"
            end
            return typeof(v)
        end,
        task = {
            spawn = function(fn, ...)
                fn(...)
            end,
            defer = function(fn, ...)
                fn(...)
            end,
            delay = function(seconds, fn)
                table.insert(h.calls, { kind = "delay", seconds = seconds, fn = fn })
                return fn
            end,
            wait = function()
                return 0
            end,
        },
        Instance = self.instanceNew and { new = self.instanceNew } or setmetatable({}, {
            __index = function()
                error("ServiceHarness: Instance is not available (the spec path must not build parts)", 2)
            end,
        }),
    }
    for _, k in { "Vector3", "CFrame", "Color3", "Enum" } do
        env[k] = roblox[k]
    end
    -- nothing of Lune, as in Loader.env: with these the code could reach Lune's own require
    for _, k in { "getfenv", "setfenv", "loadstring" } do
        env[k] = function()
            error("ServiceHarness: " .. k .. " is not available", 2)
        end
    end
    env.debug = self.L.env.debug
    env._G = self.L.env._G
    env.shared = env._G
    for k, v in self.extraEnv or {} do -- additive
        env[k] = v
    end
    local fn = luau.load(self.L.readFile(file), { debugName = file, environment = env })
    return fn()
end

-- Load `file` (a server service) as `name`; returns the module table with .Services injected.
function ServiceHarness:load(file, name)
    local mod = self:_run(file, "ServerScriptService/Server/Services/" .. name)
    mod.Services = self.services
    self.module = mod
    return mod
end

-- A fake Player. typeof(player) == "Instance" under the harness's typeof.
function ServiceHarness:player(userId, opts)
    opts = opts or {}
    local h = self
    local p = {
        __instance = true,
        UserId = userId,
        Name = opts.name or ("Player" .. tostring(userId)),
        DisplayName = opts.displayName or ("Player" .. tostring(userId)),
        Parent = self.Players,
        Character = nil,
        CharacterAdded = signal(),
        kicked = nil,
        joinData = opts.joinData or {},
    }
    p.GetJoinData = function(this)
        return this.joinData
    end
    p.Kick = function(this, message)
        this.kicked = message
    end
    p.IsA = function(_, class)
        return class == "Player"
    end
    -- in the server while parented to Players (removePlayer sets Parent = nil)
    p.IsDescendantOf = function(this, ancestor)
        return ancestor ~= nil and this.Parent == ancestor
    end
    if opts.join ~= false then
        table.insert(h.players, p)
    end
    return p
end

function ServiceHarness:removePlayer(p)
    local i = table.find(self.players, p)
    if i then
        table.remove(self.players, i)
    end
    p.Parent = nil
end

return ServiceHarness
