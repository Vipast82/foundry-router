--!nonstrict
-- ServiceLoader.lua — boots every server service (docs/ARCHITECTURE.md §3).
--
-- Contract:
--   1. Require every ModuleScript child of Services/.
--   2. Sort by .Priority ascending (ties broken by name for determinism).
--   3. Inject .Services into every service.
--   4. Call :Init() on ALL services, then :Start() on ALL.
--   5. Own the SINGLE RunService.Heartbeat connection in the game and
--      dispatch :Update(dt) to every service that defines one.
--
-- A service that errors in Init or Start is caught, logged with its name and
-- traceback, and excluded from the update set; it does NOT prevent the
-- others from loading or starting.
--
-- Exposes (for tests and diagnostics): .Loaded (service tables in boot
-- order), .InitErrors, .StartErrors, .BootLog (strings), .HeartbeatConn.

local RunService = game:GetService("RunService")
local ServicesFolder = script.Parent:WaitForChild("Services")

local ServiceLoader = {}
ServiceLoader.Name = "ServiceLoader"
ServiceLoader.Loaded = {}
ServiceLoader.InitErrors = {}
ServiceLoader.StartErrors = {}
ServiceLoader.BootLog = {}
ServiceLoader.HeartbeatConn = nil

local function log(msg)
    table.insert(ServiceLoader.BootLog, msg)
    print("[ServiceLoader] " .. msg)
end

local function logError(phase, name, err)
    warn(
        string.format("[ServiceLoader] %s error in %s: %s\n%s", phase, tostring(name), tostring(err), debug.traceback())
    )
    table.insert(ServiceLoader.BootLog, string.format("%s ERROR in %s", phase, tostring(name)))
end

local function priorityOf(mod)
    local p = mod and mod.Priority
    return typeof(p) == "number" and p or 50 -- default 50, per ARCHITECTURE.md §3
end

local function compare(a, b)
    local pa, pb = priorityOf(a.mod), priorityOf(b.mod)
    if pa ~= pb then
        return pa < pb
    end
    return a.name < b.name
end

function ServiceLoader:Boot()
    -- Re-boot is a clean slate: the module is cached, so arrays and the
    -- Heartbeat connection from a previous boot must be reset or this method
    -- double-connects and double-logs.
    for _ = #ServiceLoader.BootLog, 1, -1 do
        table.remove(ServiceLoader.BootLog)
    end
    for _ = #ServiceLoader.InitErrors, 1, -1 do
        table.remove(ServiceLoader.InitErrors)
    end
    for _ = #ServiceLoader.StartErrors, 1, -1 do
        table.remove(ServiceLoader.StartErrors)
    end
    for _ = #ServiceLoader.Loaded, 1, -1 do
        table.remove(ServiceLoader.Loaded)
    end
    if ServiceLoader.HeartbeatConn then
        ServiceLoader.HeartbeatConn:Disconnect()
        ServiceLoader.HeartbeatConn = nil
    end

    -- 1) Require every ModuleScript child of Services/.
    local entries = {}
    for _, child in ipairs(ServicesFolder:GetChildren()) do
        if child:IsA("ModuleScript") then
            local ok, mod = pcall(require, child)
            if ok and type(mod) ~= "table" then
                ok, mod = false, "the module returned a " .. typeof(mod) .. ", not a table"
            end
            if ok then
                table.insert(entries, { name = child.Name, mod = mod })
            else
                table.insert(ServiceLoader.InitErrors, { name = child.Name, error = mod })
                logError("Require", child.Name, mod)
            end
        end
    end
    table.sort(entries, compare)

    -- 2) Inject .Services: every service reaches its siblings via
    --    self.Services.<Name> (ARCHITECTURE.md §3). No service requires
    --    another directly.
    local registry = {}
    for _, entry in ipairs(entries) do
        registry[entry.name] = entry.mod
    end
    for _, entry in ipairs(entries) do
        if entry.mod.Services == nil then
            entry.mod.Services = registry
        end
    end

    -- 3) Init ALL.
    local initialized = {}
    for _, entry in ipairs(entries) do
        if typeof(entry.mod.Init) == "function" then
            local ok, err = pcall(entry.mod.Init, entry.mod)
            if ok then
                table.insert(initialized, entry)
            else
                table.insert(ServiceLoader.InitErrors, { name = entry.name, error = err })
                logError("Init", entry.name, err)
            end
        else
            table.insert(initialized, entry)
        end
    end
    log(
        string.format(
            "Init phase complete — %d services initialized, %d errors",
            #initialized,
            #ServiceLoader.InitErrors
        )
    )

    -- 4) Start ALL (only services whose Init succeeded).
    local started = {}
    for _, entry in ipairs(initialized) do
        if typeof(entry.mod.Start) == "function" then
            local ok, err = pcall(entry.mod.Start, entry.mod)
            if ok then
                table.insert(started, entry)
            else
                table.insert(ServiceLoader.StartErrors, { name = entry.name, error = err })
                logError("Start", entry.name, err)
            end
        else
            table.insert(started, entry)
        end
    end
    log(string.format("Start phase complete — %d services started, %d errors", #started, #ServiceLoader.StartErrors))

    -- 5) The single Heartbeat connection for the whole game (ARCHITECTURE.md §3).
    --    Always created: the loader owns it, and services that add Update(dt)
    --    later register into this updaters list via the shared registry.
    local updaters = {}
    for _, entry in ipairs(started) do
        if typeof(entry.mod.Update) == "function" then
            table.insert(updaters, entry)
        end
    end
    ServiceLoader.HeartbeatConn = RunService.Heartbeat:Connect(function(dt)
        for _, entry in ipairs(updaters) do
            local ok, err = pcall(entry.mod.Update, entry.mod, dt)
            if not ok then
                warn(
                    string.format(
                        "[ServiceLoader] Update error in %s: %s\n%s",
                        entry.name,
                        tostring(err),
                        debug.traceback()
                    )
                )
            end
        end
    end)

    -- Loaded = services that booted (Init + Start) cleanly, in boot order.
    for _, entry in ipairs(started) do
        table.insert(ServiceLoader.Loaded, entry.mod)
    end
    log(
        string.format(
            "Boot complete — %d services loaded, %d driven by the shared Heartbeat",
            #ServiceLoader.Loaded,
            #updaters
        )
    )

    -- Publish the boot counts on the loader INSTANCE, not only in the module table. An MCP
    -- eval peer (or any VM whose require cache never booted this module) can then read the
    -- counts the real session booted with, instead of being handed a fresh, empty module
    -- table (GateRunner's "module-fresh" case). Instance attributes
    -- survive a Rojo re-insert of an unchanged file.
    script:SetAttribute("LoadedCount", #ServiceLoader.Loaded)
    script:SetAttribute("HeartbeatCount", #updaters)
    script:SetAttribute("ErrorCount", #ServiceLoader.InitErrors + #ServiceLoader.StartErrors)
    return ServiceLoader
end

return ServiceLoader
