--!nonstrict
-- tests/GateRunner.lua — the Studio-side half of the one-command gate runner (host half:
-- tools/gate.ps1). The game's own data (EXPECTED_BOOT, MOUNTED_TESTS) is in tests/GateData.lua.
--
-- Mounted at ServerScriptService.GateRunner and StarterPlayer.StarterPlayerScripts.GateRunner
-- (default.project.json). Each function returns ONE string of raw lines; the session pastes them
-- into docs/progress/<ID>_EVIDENCE_RAW.log (gate.ps1 -Finish -StudioFile does the pasting). Gate
-- verdict lines start with "PASS: GATE" / "FAIL: GATE" at column 0 (that is what tools/gate.ps1
-- -Finish counts); suite/designed FAIL lines (negative-control evidence) are raw and are not gate
-- verdicts.
--
--   GateRunner.verifyLive(expect)
--       expect = { ["<repo path>"] = "<hash8>", ... } — git-blob hashes at HEAD, from
--       tools/hash_fnv.ps1 -Json. Per file: MATCH|MISMATCH|UNRESOLVED <path> live=<h> head=<h>
--       (+ "SKIP (unmounted)" for repo paths the datamodel does not mount), then
--       "VERIFY matched=a/b mismatched=c unresolved=d skipped=e".
--   GateRunner.boot(loaderTable?)
--       The CURRENT VM's loader state (server: ServiceLoader, client: ControllerLoader) vs
--       EXPECTED_BOOT: the captured BootLog lines plus the Init/Start error counts, one verdict
--       line. loaderTable is an optional loader MODULE TABLE (not a ModuleScript): a test injects
--       one, or a caller whose require() cache does not hold the booted table supplies the live
--       one. A module that this VM never booted prints BOOT_STATE + a FAIL naming the
--       require-cache cause instead of a misleading `loaded=0 (want N)`. PASS comes only from the
--       VM that actually booted the session. The loaders also publish LoadedCount /
--       HeartbeatCount / ErrorCount as attributes on their instances, so a VM whose require()
--       hands back a fresh (never-booted) loader module can still read the counts the real
--       session booted with (BOOT_ATTRS evidence). A boot() call never re-boots anything.
--   GateRunner.negativeControl(suiteId, stub)
--       Runs the suite's registered negative-control step and asserts it printed FAIL. stub (a
--       suite table) may be injected for tests.
--   GateRunner.run(selection)
--       selection = "full" | a RegressionIndex.subsets name | a space- or comma-separated list
--       of ids. Suites may span VMs (server and client steps in one playtest, Edit-only checks,
--       host bridges), so run() returns an executable PLAN, not an in-VM execution: boot CALLs
--       first (boot gate first), then one numbered CALL per suite step tagged with its VM and the
--       exact tool + payload (eval_server_runtime / eval_client_runtime / execute_luau (Edit) /
--       host shell), plus NOTE lines for the tightBefore windows (same tool response) and DYNARG
--       placeholders (paste a value from an earlier CALL's output). offstudio suites emit a SKIP
--       line with the host command — never a PASS. Call from the Edit datamodel (only Edit sees
--       the SSS index mount).
--   GateRunner.tally(selection, results)
--       results = { [callNumber] = "<raw output lines of that CALL>", ... } for the plan
--       run(selection) printed. Attributes captured "^PASS:" / "^FAIL:" lines to suites and
--       prints per suite
--         SUITE <id> pass=a fail=b expect=<c|UNKNOWN> designedFails=d VERDICT <PASS|FAIL|SKIP>
--       plus "PASS: GATE suite <id>" / "FAIL: GATE suite <id> — <reason>" /
--       "SKIP: GATE suite <id> — <reason>", then the regression verdict line. Zero captured
--       lines => FAIL "no evidence" (SKIP only when the suite's steps are all offstudio);
--       expectPass == nil (UNKNOWN) => FAIL until the baseline run fills it; a failed boot CALL
--       sinks the regression, and one in which every suite is SKIP is "SKIP: GATE regression".
--
-- Never edits files; never touches profile data.

local ReplicatedStorage = game:GetService("ReplicatedStorage")
local ServerScriptService = game:GetService("ServerScriptService")
local StarterPlayer = game:GetService("StarterPlayer")
local RunService = game:GetService("RunService")
local Players = game:GetService("Players")

local GateRunner = {}

-- FNV-1a 32. bit32.bxor stands in for the native `~` (this toolchain's selene build does not
-- parse `~`); the 16-bit half-multiply keeps plain double arithmetic exact — the identical result
-- to tools/hash_fnv.ps1's Int64 form and tools/hash_fnv.py.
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

-- EXPECTED_BOOT and MOUNTED_TESTS are the game's data, kept in tests/GateData.lua (mounted next
-- to this file on both sides). This file holds only the machinery.
local GateData = require(script.Parent:WaitForChild("GateData"))
local EXPECTED_BOOT = GateData.EXPECTED_BOOT

-- Read-only for checks: a check builds its fake loader tables from these numbers instead of
-- restating them (no magic numbers). `heartbeat` is the shared-Heartbeat count the loaders
-- publish as the HeartbeatCount attribute.
GateRunner.expectedBoot = EXPECTED_BOOT

-- Repo path -> datamodel instance(s), per the project map in default.project.json (re-derive
-- this if the project file drifts):
--   src/shared/<rest>  -> ReplicatedStorage.Shared.<rest>
--   src/server/<rest>  -> ServerScriptService.Server.<rest>
--   src/client/<rest>  -> StarterPlayer.StarterPlayerScripts.Client.<rest>
--   tests/<name>.lua   -> the mounts listed in GateData.MOUNTED_TESTS (targeted FindFirstChild
--                         lookups only; the execute_luau wrapper rejects subtree walks).
--   tests/checks/<name>.lua -> ServerScriptService.Checks.<name> and
--                         StarterPlayer.StarterPlayerScripts.Checks.<name>: ONE folder mount for
--                         every check, so a new check needs no default.project.json change and
--                         no MOUNTED_TESTS row.
-- The file suffix is dropped: Runtime.server.lua -> Runtime.
local CHECKS_FOLDER = "Checks"
GateRunner.checksFolder = CHECKS_FOLDER
local MOUNTED_TESTS = GateData.MOUNTED_TESTS

local function baseName(fileName)
    -- Runtime.server.lua -> Runtime; BadgeService.lua -> BadgeService
    local name = fileName:gsub("%.luau$", ""):gsub("%.lua$", "")
    return (name:gsub("%.server$", ""):gsub("%.client$", ""))
end

local function walkFrom(root, names)
    local inst = root
    for _, n in ipairs(names) do
        inst = inst:FindFirstChild(n)
        if inst == nil then
            return nil
        end
    end
    return inst
end

-- Returns { {path = "<DM path>", inst = Instance|nil}, ... } — one entry per
-- mount of the file ({} when the file is not mounted in the datamodel).
local function resolve(repoPath)
    local parts = {}
    for seg in (repoPath .. "/"):gmatch("([^/]+)/") do
        table.insert(parts, seg)
    end
    if parts[1] == "src" and #parts >= 3 then
        local rootMap = {
            shared = { ReplicatedStorage, { "Shared" } },
            server = { ServerScriptService, { "Server" } },
            client = { StarterPlayer, { "StarterPlayerScripts", "Client" } },
        }
        local entry = rootMap[parts[2]]
        if entry then
            local names = {}
            for _, n in ipairs(entry[2]) do
                table.insert(names, n)
            end
            for i = 3, #parts do
                local n = parts[i]
                if i == #parts then
                    n = baseName(n)
                end
                -- Rojo init files: Pois/init.lua IS the Pois ModuleScript (no "init" child).
                if not (i == #parts and n == "init") then
                    table.insert(names, n)
                end
            end
            local dmPath = table.concat(names, ".")
            return { { path = dmPath, inst = walkFrom(entry[1], names) } }
        end
        return {}
    end
    if parts[1] == "tests" then
        local mounts = MOUNTED_TESTS[repoPath]
        if mounts == nil and parts[2] == CHECKS_FOLDER:lower() and #parts == 3 then
            -- the tests/checks/ folder mount: found by name, no MOUNTED_TESTS row needed
            local name = baseName(parts[3])
            mounts = {
                "ServerScriptService." .. CHECKS_FOLDER .. "." .. name,
                "StarterPlayer.StarterPlayerScripts." .. CHECKS_FOLDER .. "." .. name,
            }
        end
        if mounts then
            local out = {}
            for _, dmPath in ipairs(mounts) do
                local names = {}
                for seg in (dmPath .. "."):gmatch("([^%.]+)%.") do
                    table.insert(names, seg)
                end
                local top = names[1]
                local topRoot
                if top == "ServerScriptService" then
                    topRoot = ServerScriptService
                elseif top == "StarterPlayer" then
                    topRoot = StarterPlayer
                end
                table.remove(names, 1)
                local inst = topRoot and walkFrom(topRoot, names) or nil
                table.insert(out, { path = dmPath, inst = inst })
            end
            return out
        end
        return {}
    end
    return {}
end

-- Per file: MATCH|MISMATCH|UNRESOLVED <path> live=<h> head=<h>, then the
-- VERIFY aggregate. expect maps repo path -> hash8 (git blob at HEAD).
function GateRunner.verifyLive(expect)
    local out = {}
    local matched, checked, mismatched, unresolved, skipped = 0, 0, 0, 0, 0
    local keys = {}
    for p in pairs(expect) do
        table.insert(keys, p)
    end
    table.sort(keys)
    for _, p in ipairs(keys) do
        local want = tostring(expect[p])
        local mounts = resolve(p)
        if #mounts == 0 then
            skipped += 1
            table.insert(out, "SKIP (unmounted) " .. p)
        else
            checked += 1
            local lives = {}
            local allMatch = true
            local anyMissing = false
            for _, m in ipairs(mounts) do
                local got
                -- Script/LocalScript are BaseScripts; ModuleScript is not (it
                -- derives from LuaSourceContainer in this Roblox build), so the
                -- "is a script with Source" guard must cover both families.
                if m.inst ~= nil and (m.inst:IsA("BaseScript") or m.inst:IsA("ModuleScript")) then
                    got = string.format("%08x", fnv1a32(m.inst.Source))
                else
                    got = "missing"
                    anyMissing = true
                end
                if got ~= want then
                    allMatch = false
                end
                table.insert(lives, got)
            end
            local live = table.concat(lives, "/")
            if allMatch then
                matched += 1
                table.insert(out, string.format("MATCH %s live=%s head=%s", p, live, want))
            elseif anyMissing then
                unresolved += 1
                table.insert(out, string.format("UNRESOLVED %s live=%s head=%s", p, live, want))
            else
                mismatched += 1
                table.insert(out, string.format("MISMATCH %s live=%s head=%s", p, live, want))
            end
        end
    end
    table.insert(
        out,
        string.format(
            "VERIFY matched=%d/%d mismatched=%d unresolved=%d skipped=%d",
            matched,
            checked,
            mismatched,
            unresolved,
            skipped
        )
    )
    return table.concat(out, "\n")
end

-- Read-only liveness context for the BOOT_STATE branch: what a VM that
-- cannot see the booted loader table CAN still see of a running session. Raw
-- context lines — never a verdict, never a substitute for the boot gate.
local function sessionContext(isServer)
    local mounted = -1
    if isServer then
        local srv = ServerScriptService:FindFirstChild("Server")
        local services = srv and srv:FindFirstChild("Services")
        mounted = services and #services:GetChildren() or -1
    else
        local lp = Players.LocalPlayer
        local pps = lp and lp:FindFirstChild("PlayerScripts")
        local client = pps and pps:FindFirstChild("Client")
        mounted = client and #client:GetChildren() or -1
    end
    local remotes = ReplicatedStorage:FindFirstChild("Remotes")
    return string.format(
        "SESSION players=%d mounted=%d remotes=%d",
        #Players:GetPlayers(),
        mounted,
        remotes and #remotes:GetChildren() or -1
    )
end

-- The boot counts a check may read. "LoadedCount / HeartbeatCount /
-- ErrorCount" are what both loaders SetAttribute (src/server/ServiceLoader.lua,
-- src/client/ControllerLoader.lua); EXPECTED_BOOT carries the same three numbers, so
-- a suite can compare the published counts with the expected ones through ONE source.
-- The GetAttribute reads are pcall-guarded: a harness that stubs instances (the Lune
-- Loader in tests/lune/lib/Loader.luau) has no attributes and must not error.
local function readAttributes(inst)
    if inst == nil then
        return nil, nil, nil
    end
    local ok, loaded, heartbeat, errors = pcall(function()
        return inst:GetAttribute("LoadedCount"), inst:GetAttribute("HeartbeatCount"), inst:GetAttribute("ErrorCount")
    end)
    if ok then
        return loaded, heartbeat, errors
    end
    return nil, nil, nil
end

function GateRunner.loaderAttributes(isServer)
    local out = {}
    if isServer then
        local srv = ServerScriptService:FindFirstChild("Server")
        local sl = srv and srv:FindFirstChild("ServiceLoader")
        if sl ~= nil then
            out.found = true
            out.loaded, out.heartbeat, out.errors = readAttributes(sl)
        end
        return out
    end
    local candidates = {}
    local lp = Players.LocalPlayer
    local pps = lp and lp:FindFirstChild("PlayerScripts")
    local client = pps and pps:FindFirstChild("Client")
    if client ~= nil then
        table.insert(candidates, client:FindFirstChild("ControllerLoader"))
    end
    local sps = StarterPlayer:FindFirstChild("StarterPlayerScripts")
    local template = sps and sps:FindFirstChild("Client")
    if template ~= nil then
        table.insert(candidates, template:FindFirstChild("ControllerLoader"))
    end
    for _, inst in ipairs(candidates) do
        if inst ~= nil then
            out.found = true
            local loaded, heartbeat, errors = readAttributes(inst)
            if loaded ~= nil then
                out.loaded, out.heartbeat, out.errors = loaded, heartbeat, errors
                break
            end
        end
    end
    return out
end

function GateRunner.bootVerdictFromAttributes(out, side, attrs)
    local exp = EXPECTED_BOOT[side]
    local loaded, heartbeat, errors = attrs.loaded, attrs.heartbeat, attrs.errors
    table.insert(
        out,
        string.format(
            "BOOT_ATTRS %s loaded=%s heartbeat=%s errors=%s (read from the loader instance attributes)",
            side,
            tostring(loaded),
            tostring(heartbeat),
            tostring(errors)
        )
    )
    if loaded == exp.loaded and heartbeat == exp.heartbeat and errors == exp.errors then
        table.insert(
            out,
            string.format(
                "PASS: BOOT counts == EXPECTED_BOOT, 0 errors (%s — %d loaded, %d Heartbeat, loader attributes)",
                side,
                exp.loaded,
                exp.heartbeat
            )
        )
    else
        table.insert(
            out,
            string.format(
                "FAIL: GATE boot (%s) — attributes loaded=%s (want %d), heartbeat=%s (want %d), errors=%s (want %d)",
                side,
                tostring(loaded),
                exp.loaded,
                tostring(heartbeat),
                exp.heartbeat,
                tostring(errors),
                exp.errors
            )
        )
    end
end

-- The current VM's loader state vs EXPECTED_BOOT. Server: ServiceLoader at
-- ServerScriptService.Server.ServiceLoader (src/server/ServiceLoader.lua).
-- Client: ControllerLoader at StarterPlayer.StarterPlayerScripts.Client.
-- ControllerLoader (the client mirrors the loader API: .Loaded, .InitErrors,
-- .StartErrors, .BootLog — plain strings, no [ServiceLoader] prefix).
-- `loaderTable` is an optional loader MODULE TABLE to verify instead of
-- the one this VM's require() would return.
function GateRunner.boot(loaderTable)
    local out = {}
    local isServer = RunService:IsServer()
    local side = isServer and "server" or "client"
    local exp = EXPECTED_BOOT[side]
    local injected = loaderTable ~= nil
    local loader = loaderTable
    if loader == nil then
        if isServer then
            local srv = ServerScriptService:FindFirstChild("Server")
            local sl = srv and srv:FindFirstChild("ServiceLoader")
            if sl and sl:IsA("ModuleScript") then
                loader = require(sl)
            end
        else
            -- The SPS template is instantiated per player on join; the booted
            -- state lives in the LOCAL player's PlayerScripts copy, not the
            -- (never-booted) template.
            local lp = Players.LocalPlayer
            local pps = lp and lp:FindFirstChild("PlayerScripts")
            local client = pps and pps:FindFirstChild("Client")
            local cl = client and client:FindFirstChild("ControllerLoader")
            if cl and cl:IsA("ModuleScript") then
                loader = require(cl)
            end
        end
    end
    if loader == nil then
        -- No loader table, but the loader INSTANCE may still carry the
        -- counts the session booted with (the loaders publish them as attributes).
        -- Those are evidence about the real session, so they can decide the verdict;
        -- a missing instance stays the honest "loader not found" FAIL.
        local attrs = GateRunner.loaderAttributes(isServer)
        if attrs.found then
            table.insert(
                out,
                "BOOT_STATE "
                    .. side
                    .. " module-unavailable ("
                    .. (isServer and "Server.ServiceLoader not requireable from this VM" or "Client.ControllerLoader not requireable from this VM")
                    .. ")"
            )
            table.insert(out, sessionContext(isServer))
            GateRunner.bootVerdictFromAttributes(out, side, attrs)
            return table.concat(out, "\n")
        end
        table.insert(
            out,
            "FAIL: GATE boot ("
                .. side
                .. ") — loader not found ("
                .. (isServer and "ServiceLoader missing or not a ModuleScript" or "Client.ControllerLoader missing under LocalPlayer PlayerScripts")
                .. ")"
        )
        return table.concat(out, "\n")
    end
    -- A loader that resolves but carries no Loaded array is a different fault
    -- from a missing one (the injected-table case must say so).
    if type(loader) ~= "table" or type(loader.Loaded) ~= "table" then
        table.insert(
            out,
            "FAIL: GATE boot ("
                .. side
                .. ") — "
                .. (injected and "injected loader table" or "required loader module")
                .. " has no Loaded array (checked "
                .. (injected and "a caller-supplied table" or (isServer and "ServerScriptService.Server.ServiceLoader" or "Client.ControllerLoader"))
                .. ")"
        )
        return table.concat(out, "\n")
    end
    local loaded = #loader.Loaded
    local errors = (loader.InitErrors and #loader.InitErrors or 0) + (loader.StartErrors and #loader.StartErrors or 0)
    local log = {}
    for _, e in ipairs(loader.BootLog or {}) do
        table.insert(log, e.Line or tostring(e))
    end
    local linePresent = false
    for _, line in ipairs(log) do
        if line == exp.line then
            linePresent = true
            break
        end
    end
    -- The never-booted-module case. A require() that runs somewhere the loader was never
    -- booted hands back a FRESH module: every boot field present, every one of them empty. Two
    -- known causes: the `execute_luau` eval thread keeps a separate require cache, and with
    -- `rojo serve` connected Rojo re-inserts the loader ModuleScripts after the play-start
    -- scripts ran, so an eval-side require() is fresh even inside the session's own VMs. Either
    -- way this is an unavailable reading, not a boot with zero services.
    -- It stays a FAIL: only the VM that booted the session can prove the boot, and calling
    -- Boot() here to fill a fresh module in would let a session that never booted print PASS
    -- (never weaken a test).
    if loaded == 0 and errors == 0 and #log == 0 and not injected then
        local attrs = GateRunner.loaderAttributes(isServer)
        table.insert(out, string.format("BOOT_STATE %s module-fresh (this VM's require cache never booted it)", side))
        table.insert(out, sessionContext(isServer))
        if attrs.found and attrs.loaded ~= nil then
            GateRunner.bootVerdictFromAttributes(out, side, attrs)
            return table.concat(out, "\n")
        end
        table.insert(
            out,
            string.format(
                "FAIL: GATE boot (%s) module state unavailable — require() returned a never-booted loader and the loader instance carries no boot-count attributes; run this CALL with %s (shares the play session's require cache) or pass that VM's loader table to boot() — or check that the sprint's loaders publish LoadedCount / HeartbeatCount / ErrorCount",
                side,
                isServer and "robloxstudio-mcp eval_server_runtime" or "robloxstudio-mcp eval_client_runtime"
            )
        )
        return table.concat(out, "\n")
    end
    table.insert(out, string.format("BOOT(%s) loaded=%d errors=%d", side, loaded, errors))
    for _, line in ipairs(log) do
        table.insert(out, "BOOTLOG " .. line)
    end
    if loaded == exp.loaded and errors == exp.errors and linePresent then
        table.insert(
            out,
            string.format(
                "PASS: BOOT counts == EXPECTED_BOOT, 0 errors (%s — %d loaded, boot line present)",
                side,
                loaded
            )
        )
    else
        table.insert(
            out,
            string.format(
                "FAIL: GATE boot (%s) — loaded=%d (want %d), errors=%d (want %d), line=%s",
                side,
                loaded,
                exp.loaded,
                errors,
                exp.errors,
                linePresent and "present" or "MISSING"
            )
        )
    end
    return table.concat(out, "\n")
end

-- Runs suite.negativeControl() (registered per the check API, docs/playbooks/templates/check_template.lua) and
-- requires its line to print FAIL. A suite that PASSES the negative control
-- (i.e. did not detect the fault it was seeded with) is a gate FAIL.
-- suiteId is a display tag only (the suite's own step owns the prefix);
-- stub lets tests inject a fake suite table.
function GateRunner.negativeControl(suiteId, stub)
    local out = {}
    local suite = stub
    if suite == nil then
        -- SSS first (server VM / Edit DM), then SPS (client VM, where the
        -- double-mounted suites are reachable).
        local found = ServerScriptService:FindFirstChild(suiteId)
        local sps = StarterPlayer:FindFirstChild("StarterPlayerScripts")
        if found == nil and sps then
            found = sps:FindFirstChild(suiteId)
        end
        -- fallback: the tests/checks/ folder mount, by name
        if found == nil then
            local sssChecks = ServerScriptService:FindFirstChild(CHECKS_FOLDER)
            found = sssChecks and sssChecks:FindFirstChild(suiteId)
        end
        if found == nil and sps then
            local spsChecks = sps:FindFirstChild(CHECKS_FOLDER)
            found = spsChecks and spsChecks:FindFirstChild(suiteId)
        end
        if found and found:IsA("ModuleScript") then
            suite = require(found)
        end
    end
    if suite == nil then
        table.insert(
            out,
            "FAIL: GATE negativeControl (" .. suiteId .. ") — suite not found (SSS/SPS) or not a ModuleScript"
        )
        return table.concat(out, "\n")
    end
    if type(suite.negativeControl) ~= "function" then
        table.insert(
            out,
            "FAIL: GATE negativeControl ("
                .. suiteId
                .. ") — suite has no negativeControl() step (register one per the check API, or pass a stub)"
        )
        return table.concat(out, "\n")
    end
    local line = suite.negativeControl()
    table.insert(out, line)
    if type(line) == "string" and line:find("^FAIL") == 1 then
        table.insert(
            out,
            "PASS: GATE negativeControl (" .. suiteId .. ") — suite negative control printed FAIL as designed"
        )
    else
        table.insert(
            out,
            "FAIL: GATE negativeControl (" .. suiteId .. ") | expected a FAIL line, got: " .. tostring(line)
        )
    end
    return table.concat(out, "\n")
end

-- run / tally (plan + score) ----------------------------------------------------------------
-- A full regression spans VMs: some suites interleave server and client steps inside one
-- playtest, some run per their header runbooks (fresh VMs / host bridges), some run off-Studio
-- entirely. No single in-VM call can
-- drive that, so run() emits the numbered CALL plan (one tool call per line)
-- and tally() scores the captured raw outputs against the index baselines.

local VM_TOOL = {
    server = "robloxstudio-mcp eval_server_runtime",
    client = "robloxstudio-mcp eval_client_runtime",
    edit = "Roblox_Studio execute_luau (datamodel Edit)",
}

local function loadIndex()
    local inst = ServerScriptService:FindFirstChild("RegressionIndex")
    if not (inst and inst:IsA("ModuleScript")) then
        return nil
    end
    return require(inst)
end

local function byIdMap(index)
    local m = {}
    for _, e in ipairs(index.entries) do
        m[e.id] = e
    end
    return m
end

-- selection -> ordered entry list, label, err
local function selectEntries(index, selection)
    if selection == "full" then
        return index.entries, "full"
    end
    local byId = byIdMap(index)
    local subset = index.subsets[selection]
    if subset ~= nil then
        local members = {}
        for _, id in ipairs(subset) do
            members[id] = true
        end
        local out = {}
        for _, e in ipairs(index.entries) do
            if members[e.id] then
                table.insert(out, e)
            end
        end
        return out, "subset:" .. selection
    end
    local ids = {}
    for part in (selection .. " "):gmatch("([^,%s]+)") do
        table.insert(ids, part)
    end
    local out = {}
    for _, id in ipairs(ids) do
        local e = byId[id]
        if e == nil then
            return nil, nil, "unknown id " .. id
        end
        table.insert(out, e)
    end
    return out, table.concat(ids, "+")
end

local function stepVm(step, entry)
    if step ~= "main" then
        local vm = step:match("^(%w+)%.")
        if vm ~= nil then
            return vm
        end
    end
    return entry.vm
end

-- "<Service>.<a>.<b>" -> require(game:GetService("<Service>"):WaitForChild("a"):WaitForChild("b"));
-- one WaitForChild per segment, so the tests/checks/ folder mount
-- (ServerScriptService.Checks.<name>) works as well as a direct mount.
local function mountRequireExpr(dmPath)
    local segs = {}
    for seg in (dmPath .. "."):gmatch("([^%.]+)%.") do
        table.insert(segs, seg)
    end
    local top = segs[1]
    local minSegs = top == "StarterPlayer" and 3 or 2
    if (top ~= "ServerScriptService" and top ~= "StarterPlayer") or #segs < minSegs then
        return "error(\"unknown mount path " .. dmPath .. "\")"
    end
    local expr = "game:GetService(\"" .. top .. "\")"
    for i = 2, #segs do
        expr ..= ":WaitForChild(\"" .. segs[i] .. "\")"
    end
    return "require(" .. expr .. ")"
end
GateRunner._mountRequireExpr = mountRequireExpr -- read-only, for specs

-- call plan: boot CALLs 1-2, then one row per suite step, in run order
local function buildPlan(entries)
    local rows = {
        { callNo = 1, kind = "boot", vm = "server" },
        { callNo = 2, kind = "boot", vm = "client" },
    }
    local n = 2
    for _, e in ipairs(entries) do
        for si, step in ipairs(e.steps) do
            n += 1
            table.insert(
                rows,
                { callNo = n, kind = "call", entry = e, stepIdx = si, step = step, vm = stepVm(step, e) }
            )
        end
    end
    return rows
end

local function emitCall(out, row)
    local e = row.entry
    local num = row.callNo
    if row.vm == "offstudio" then
        table.insert(
            out,
            string.format(
                "CALL %d [vm=host] SKIP (offstudio — run %s) :: recorded as SKIP, never as PASS",
                num,
                e.notes ~= "" and e.notes or "the suite's host tool"
            )
        )
        return
    end
    if e.loader == "bridge" or row.step == "main" then
        table.insert(
            out,
            string.format(
                "CALL %d [vm=%s] MANUAL (bridge) :: run tests/%s.lua per its header runbook in a fresh %s VM (host bridge per its notes where named); capture every raw PASS:/FAIL: line as CALL %d's result",
                num,
                row.vm,
                e.file,
                row.vm:upper(),
                num
            )
        )
        return
    end
    local expr = row.step:sub(row.vm:len() + 2)
    local payload
    if row.vm == "server" then
        payload = (
            "local S = "
            .. mountRequireExpr(e.mounts.server)
            .. "; local P1 = (game:GetService(\"Players\"):GetPlayers()[1] or error(\"no player in world\")); return ("
            .. expr
            .. ")"
        )
    elseif row.vm == "client" then
        payload = (
            "local S = "
            .. mountRequireExpr(e.mounts.client)
            .. "; local P1 = game:GetService(\"Players\").LocalPlayer; return ("
            .. expr
            .. ")"
        )
    elseif row.vm == "edit" then
        payload = "return (" .. expr .. ")"
    else
        table.insert(
            out,
            string.format("CALL %d [vm=%s] MANUAL :: %s", num, row.vm, e.hostCmd or "no hostCmd in index — operator")
        )
        return
    end
    if e.tightBefore ~= nil and table.find(e.tightBefore, row.stepIdx) then
        table.insert(
            out,
            string.format(
                "NOTE %s: CALL %d must be issued back-to-back with CALL %d in ONE tool response (client timing window)",
                e.id,
                num,
                num - 1
            )
        )
    end
    if expr:find("<[%w_]+>") ~= nil then
        table.insert(
            out,
            string.format(
                "NOTE %s: CALL %d is DYNARG — paste the <token> value from the marked earlier CALL's raw output before executing (see %s notes)",
                e.id,
                num,
                e.id
            )
        )
    end
    table.insert(out, string.format("CALL %d [vm=%s] %s :: %s", num, row.vm, VM_TOOL[row.vm] or row.vm, payload))
end

function GateRunner.run(selection)
    local index = loadIndex()
    if index == nil then
        return "FAIL: GATE regression (run) — RegressionIndex not mounted at ServerScriptService.RegressionIndex (Rojo sync required)"
    end
    local entries, label, err = selectEntries(index, selection)
    if entries == nil then
        return "FAIL: GATE regression (run) — " .. err
    end
    local out = {}
    table.insert(
        out,
        string.format(
            "REGRESSION PLAN %s — %d suite(s), resolved from ServerScriptService.RegressionIndex",
            label,
            #entries
        )
    )
    table.insert(
        out,
        "NOTE start a solo playtest FIRST if not running (real player in world; client suites need live client VMs; fresh Studio process for long flows per entry notes)."
    )
    table.insert(
        out,
        "NOTE boot-gate-first: execute CALL 1-2 before any suite CALL; any boot error stops the line. CALL 1-2 must run in the play session's own VMs (robloxstudio-mcp eval_server_runtime / eval_client_runtime): a Roblox_Studio execute_luau peer has its own require cache, so there it can only ever print BOOT_STATE, never a boot PASS."
    )
    table.insert(
        out,
        "CALL 1 [vm=server] robloxstudio-mcp eval_server_runtime :: return (require(game:GetService(\"ServerScriptService\"):WaitForChild(\"GateRunner\")).boot())"
    )
    table.insert(
        out,
        "CALL 2 [vm=client] robloxstudio-mcp eval_client_runtime :: return (require(game:GetService(\"StarterPlayer\"):WaitForChild(\"StarterPlayerScripts\"):WaitForChild(\"GateRunner\")).boot())"
    )
    local rows = buildPlan(entries)
    for _, row in ipairs(rows) do
        if row.kind == "call" then
            emitCall(out, row)
        end
    end
    table.insert(
        out,
        string.format(
            "NOTE when all CALLs are done: from execute_luau (datamodel Edit) run require(game:GetService(\"ServerScriptService\"):WaitForChild(\"GateRunner\")).tally(\"%s\", {[callNumber] = \"<raw lines of that CALL>\", ...}) — one SUITE line + one PASS:/FAIL:/SKIP: GATE suite line per suite.",
            selection
        )
    )
    return table.concat(out, "\n")
end

function GateRunner.tally(selection, results)
    local index = loadIndex()
    if index == nil then
        return "FAIL: GATE regression (tally) — RegressionIndex not mounted at ServerScriptService.RegressionIndex (Rojo sync required)"
    end
    if type(results) ~= "table" then
        return "FAIL: GATE regression (tally) — results must be a table {[callNumber] = '<raw output lines>'}"
    end
    local entries, label, err = selectEntries(index, selection)
    if entries == nil then
        return "FAIL: GATE regression (tally) — " .. err
    end
    local rows = buildPlan(entries)
    local planByCall = {}
    for _, row in ipairs(rows) do
        planByCall[row.callNo] = row
    end

    local function countLines(text)
        local p, f, c = 0, 0, 0
        for line in (text .. "\n"):gmatch("([^\r\n]*)\r?\n") do
            if line:sub(1, 6) == "PASS: " then
                p += 1
            elseif line:sub(1, 6) == "FAIL: " then
                f += 1
            end
            if line:match("^%S") ~= nil then
                c += 1
            end
        end
        return p, f, c
    end

    local perSuite = {}
    local bootBad = false
    for callNo, raw in pairs(results) do
        if type(raw) ~= "string" then
            continue
        end
        local row = planByCall[callNo]
        if row == nil or row.kind == "boot" then
            if raw:find("FAIL: GATE boot", 1, true) ~= nil then
                bootBad = true
            end
        else
            local s = perSuite[row.entry.id] or { pass = 0, fail = 0, captured = 0, skipped = 0 }
            if row.vm == "offstudio" then
                -- host-tool output is off-Studio evidence; only the SKIP itself counts
                s.skipped += 1
            else
                local p, f, c = countLines(raw)
                s.pass += p
                s.fail += f
                s.captured += c
            end
            perSuite[row.entry.id] = s
        end
    end

    local out = {}
    local ok, skipped, failed = 0, 0, 0
    for _, e in ipairs(entries) do
        local s = perSuite[e.id] or { pass = 0, fail = 0, captured = 0, skipped = 0 }
        local expect = e.expectPass
        local dFail = e.designedFails or 0
        local verdict, reason
        if s.captured == 0 and s.skipped > 0 then
            verdict = "SKIP"
            reason = "offstudio suite — run its host tool per the entry notes; recorded as SKIP, never as PASS"
        elseif s.captured == 0 then
            verdict = "FAIL"
            reason = "no captured lines (no evidence)"
        elseif expect == nil then
            verdict = "FAIL"
            reason = string.format(
                "expect UNKNOWN — observed pass=%d fail=%d (fill expectPass after the baseline run)",
                s.pass,
                s.fail
            )
        elseif s.pass == expect and s.fail == dFail then
            verdict = "PASS"
        else
            verdict = "FAIL"
            reason = string.format("pass=%d (want %d), fail=%d (want designedFails=%d)", s.pass, expect, s.fail, dFail)
        end
        if verdict == "PASS" then
            ok += 1
        elseif verdict == "SKIP" then
            skipped += 1
        else
            failed += 1
        end
        table.insert(
            out,
            string.format(
                "SUITE %s pass=%d fail=%d expect=%s designedFails=%d VERDICT %s%s",
                e.id,
                s.pass,
                s.fail,
                expect == nil and "UNKNOWN" or tostring(expect),
                dFail,
                verdict,
                reason ~= nil and (" — " .. reason) or ""
            )
        )
        if verdict == "PASS" then
            table.insert(out, "PASS: GATE suite " .. e.id)
        elseif verdict == "SKIP" then
            table.insert(out, "SKIP: GATE suite " .. e.id .. " — " .. reason)
        else
            table.insert(out, "FAIL: GATE suite " .. e.id .. " — " .. reason)
        end
    end
    table.insert(
        out,
        string.format(
            "GATE regression %s — pass=%d skip=%d fail=%d of %d suite(s)",
            label,
            ok,
            skipped,
            failed,
            #entries
        )
    )
    if bootBad then
        table.insert(out, "FAIL: GATE regression " .. label .. " — boot gate failed (see CALL 1/2 raw output)")
    elseif failed == 0 and ok == 0 then
        table.insert(out, "SKIP: GATE regression " .. label .. " — nothing ran: no suite has a result")
    elseif failed == 0 then
        table.insert(out, "PASS: GATE regression " .. label)
    else
        table.insert(out, "FAIL: GATE regression " .. label .. " — " .. failed .. " suite(s) failing")
    end
    return table.concat(out, "\n")
end

return GateRunner
