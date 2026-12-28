--!nonstrict
-- ControllerLoader.lua — boots every client controller + UI module
-- (docs/ARCHITECTURE.md §3, client mirror).
--
-- Mirrors ServiceLoader for src/client/Controllers/ and src/client/UI/:
--   1. Require every ModuleScript child of both folders.
--   2. Sort by .Priority ascending (ties broken by name).
--   3. Inject .Controllers into every module.
--   4. :Init() on all, then :Start() on all.
--   5. Own the SINGLE Heartbeat connection in the client and dispatch
--      :Update(dt) to every module that defines one.
--
-- A module that errors in Init or Start is caught, logged with its name and
-- traceback, and excluded from the update set; it does not stop the others.
--
-- Exposes: .Loaded, .InitErrors, .StartErrors, .BootLog, .HeartbeatConn.

local RunService = game:GetService("RunService")
local Client = script.Parent
local ControllersFolder = Client:WaitForChild("Controllers")
-- UI/ is optional: a game with no UI modules yet has no folder (git keeps no empty folders).
local UIFolder = Client:FindFirstChild("UI")

local ControllerLoader = {}
ControllerLoader.Name = "ControllerLoader"
ControllerLoader.Loaded = {}
ControllerLoader.InitErrors = {}
ControllerLoader.StartErrors = {}
ControllerLoader.BootLog = {}
ControllerLoader.HeartbeatConn = nil

local function log(msg)
    table.insert(ControllerLoader.BootLog, msg)
    print("[ControllerLoader] " .. msg)
end

local function logError(phase, name, err)
    warn(
        string.format(
            "[ControllerLoader] %s error in %s: %s\n%s",
            phase,
            tostring(name),
            tostring(err),
            debug.traceback()
        )
    )
    table.insert(ControllerLoader.BootLog, string.format("%s ERROR in %s", phase, tostring(name)))
end

local function priorityOf(mod)
    local p = mod and mod.Priority
    return typeof(p) == "number" and p or 50
end

local function compare(a, b)
    local pa, pb = priorityOf(a.mod), priorityOf(b.mod)
    if pa ~= pb then
        return pa < pb
    end
    return a.name < b.name
end

local function collect(folder)
    local out = {}
    for _, child in ipairs(folder:GetChildren()) do
        if child:IsA("ModuleScript") then
            local ok, mod = pcall(require, child)
            if ok and type(mod) ~= "table" then
                ok, mod = false, "the module returned a " .. typeof(mod) .. ", not a table"
            end
            if ok then
                table.insert(out, { name = child.Name, mod = mod })
            else
                table.insert(ControllerLoader.InitErrors, { name = child.Name, error = mod })
                logError("Require", child.Name, mod)
            end
        end
    end
    return out
end

function ControllerLoader:Boot()
    local entries = collect(ControllersFolder)
    for _, e in ipairs(UIFolder and collect(UIFolder) or {}) do
        table.insert(entries, e)
    end
    table.sort(entries, compare)

    -- Inject .Controllers: every module reaches its siblings via
    -- self.Controllers.<Name> (ARCHITECTURE.md §3).
    local registry = {}
    for _, entry in ipairs(entries) do
        registry[entry.name] = entry.mod
    end
    for _, entry in ipairs(entries) do
        if entry.mod.Controllers == nil then
            entry.mod.Controllers = registry
        end
    end

    -- Init ALL.
    local initialized = {}
    for _, entry in ipairs(entries) do
        if typeof(entry.mod.Init) == "function" then
            local ok, err = pcall(entry.mod.Init, entry.mod)
            if ok then
                table.insert(initialized, entry)
            else
                table.insert(ControllerLoader.InitErrors, { name = entry.name, error = err })
                logError("Init", entry.name, err)
            end
        else
            table.insert(initialized, entry)
        end
    end
    log(
        string.format(
            "Init phase complete — %d modules initialized, %d errors",
            #initialized,
            #ControllerLoader.InitErrors
        )
    )

    -- Start ALL (only modules whose Init succeeded).
    local started = {}
    for _, entry in ipairs(initialized) do
        if typeof(entry.mod.Start) == "function" then
            local ok, err = pcall(entry.mod.Start, entry.mod)
            if ok then
                table.insert(started, entry)
            else
                table.insert(ControllerLoader.StartErrors, { name = entry.name, error = err })
                logError("Start", entry.name, err)
            end
        else
            table.insert(started, entry)
        end
    end
    log(
        string.format("Start phase complete — %d modules started, %d errors", #started, #ControllerLoader.StartErrors)
    )

    -- The single Heartbeat connection for the whole client.
    -- Heartbeat, not RenderStepped: RenderStepped fires only when frames are
    -- presented and starves in non-presenting sessions (measured:
    -- 0 fires vs 121 Heartbeat fires in 2s client-side); the server-side
    -- ServiceLoader already owns Heartbeat, so the client mirrors it.
    local updaters = {}
    for _, entry in ipairs(started) do
        if typeof(entry.mod.Update) == "function" then
            table.insert(updaters, entry)
        end
    end
    if #updaters > 0 then
        ControllerLoader.HeartbeatConn = RunService.Heartbeat:Connect(function(dt)
            for _, entry in ipairs(updaters) do
                local ok, err = pcall(entry.mod.Update, entry.mod, dt)
                if not ok then
                    warn(
                        string.format(
                            "[ControllerLoader] Update error in %s: %s\n%s",
                            entry.name,
                            tostring(err),
                            debug.traceback()
                        )
                    )
                end
            end
        end)
    end

    -- Loaded = modules that booted cleanly, in boot order.
    for _, entry in ipairs(started) do
        table.insert(ControllerLoader.Loaded, entry.mod)
    end
    log(
        string.format(
            "Boot complete — %d modules loaded, %d driven by the shared Heartbeat",
            #ControllerLoader.Loaded,
            #updaters
        )
    )

    -- Publish the boot counts on the loader INSTANCE (this player's PlayerScripts copy —
    -- the one that actually booted), so a VM that cannot require the booted module can
    -- still read the real counts (GateRunner's "module-fresh" case).
    script:SetAttribute("LoadedCount", #ControllerLoader.Loaded)
    script:SetAttribute("HeartbeatCount", #updaters)
    script:SetAttribute("ErrorCount", #ControllerLoader.InitErrors + #ControllerLoader.StartErrors)
    return ControllerLoader
end

return ControllerLoader
