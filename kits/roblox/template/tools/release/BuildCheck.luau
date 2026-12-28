--!nocheck
-- tools/release/BuildCheck.luau - the pure part of tools/release/check_build.luau.
-- Works on any Instance root (a DataModel read from a built place, or a seeded Folder tree in the
-- Lune spec), so the same rules judge the real release place and the seeded negative controls.
--   M.check(root, repo, allow) -> { ok = bool, lines = { "PASS: ..." | "FAIL: ..." | "INFO: ..." } }
--   repo  = { assetFolders = {names}, materialVariants = {names} }  (read from assets/roblox)
--   allow = { { instance = "<full name>", text = "<trimmed code line>", reason = "...", underStudio = bool? } }
local M = {}

-- instances that must not exist in the release place (by name; Dev and stories are folders)
M.FORBIDDEN_NAMES = { "Checks", "GateRunner", "GateData", "RegressionIndex", "TestLib" }
M.FORBIDDEN_FOLDERS = { "Dev", "stories" }
-- full names of modules the game strips from its release build (release.project.json
-- globIgnorePaths), e.g. "ReplicatedStorage.Shared.Util.DebugDump". Empty in a new game.
M.STRIPPED_MODULES = {}
-- names the require scan looks for next to a require( / WaitForChild( / FindFirstChild( call
M.SCAN_NAMES = {
    "Dev",
    "stories",
    "TestLib",
    "Checks",
    "GateRunner",
    "GateData",
    "RegressionIndex",
}
-- every stripped module's own name is scanned too
for _, full in M.STRIPPED_MODULES do
    table.insert(M.SCAN_NAMES, (full:match("([^%.]+)$")))
end

local function lastName(full)
    return full:match("([^%.]+)$")
end

-- the source as an array of lines with comments blanked (line numbers kept)
function M.codeLines(src)
    local out = {}
    local blockClose = nil
    local n = 0
    for line in (src .. "\n"):gmatch("(.-)\r?\n") do
        n += 1
        local buf = {}
        local i = 1
        local len = #line
        local quote = nil
        while i <= len do
            if blockClose then
                local _, e = line:find(blockClose, i, true)
                if e then
                    i = e + 1
                    blockClose = nil
                else
                    i = len + 1
                end
            else
                local c = line:sub(i, i)
                if quote then
                    table.insert(buf, c)
                    if c == "\\" then
                        table.insert(buf, line:sub(i + 1, i + 1))
                        i += 1
                    elseif c == quote then
                        quote = nil
                    end
                    i += 1
                elseif c == "\"" or c == "'" then
                    quote = c
                    table.insert(buf, c)
                    i += 1
                elseif c == "-" and line:sub(i + 1, i + 1) == "-" then
                    local eq = line:match("^%-%-%[(=*)%[", i)
                    if eq then
                        blockClose = "]" .. eq .. "]"
                        i += 4 + #eq
                    else
                        i = len + 1
                    end
                else
                    table.insert(buf, c)
                    i += 1
                end
            end
        end
        out[n] = table.concat(buf)
    end
    return out
end

local function trim(s)
    return (s:gsub("^%s+", ""):gsub("%s+$", ""))
end

local function indentOf(s)
    return #(s:match("^[ \t]*"))
end

local function namesStripped(t)
    for _, name in M.SCAN_NAMES do
        if t:find("%f[%w_]" .. name .. "%f[^%w_]") then
            return name
        end
    end
    if t:find("%f[%w_][%w_]+_check%f[^%w_]") then
        return "*_check"
    end
    return nil
end

-- hits of one source: { { line = n, text = trimmed, name = matched name } }
function M.scanSource(src)
    local hits = {}
    local lines = M.codeLines(src)
    for n, t in lines do
        if t:find("require%s*%(") or t:find("WaitForChild%s*%(") or t:find("FindFirstChild%s*%(") then
            local name = namesStripped(t)
            if name then
                table.insert(hits, { line = n, text = trim(t), name = name })
            end
        end
    end
    return hits, lines
end

-- true when the statement around line n sits in an `if ... studio ...` (condition or body)
function M.underStudio(lines, n)
    local here = indentOf(lines[n])
    for k = n - 1, 1, -1 do
        local t = lines[k]
        if trim(t) ~= "" and indentOf(t) < here then
            if trim(t):match("^end") then
                return false
            end
            if trim(t):match("^if[%s%(]") or trim(t) == "if" then
                local header = {}
                for j = k, #lines do
                    table.insert(header, lines[j])
                    if lines[j]:find("%f[%w_]then%f[^%w_]") then
                        break
                    end
                end
                return table.concat(header, " "):find("%f[%w_]studio%f[^%w_]") ~= nil
            end
        end
    end
    return false
end

-- third-party Wally packages are not ours: their own test code asks for Packages.Dev, not for a stripped module
M.SCAN_SKIP_PREFIXES = { "ReplicatedStorage.Packages.", "ServerScriptService.ServerPackages." }

local function isScript(inst)
    if inst.ClassName ~= "Script" and inst.ClassName ~= "LocalScript" and inst.ClassName ~= "ModuleScript" then
        return false
    end
    local full = inst:GetFullName() .. "."
    for _, p in M.SCAN_SKIP_PREFIXES do
        if full:sub(1, #p) == p then
            return false
        end
    end
    return true
end

function M.check(root, repo, allow)
    local lines = {}
    local ok = true
    local function pass(s)
        table.insert(lines, "PASS: " .. s)
    end
    local function fail(s)
        ok = false
        table.insert(lines, "FAIL: " .. s)
    end
    local function info(s)
        table.insert(lines, "INFO: " .. s)
    end

    local all = root:GetDescendants()
    local byFull = {}
    for _, d in all do
        byFull[d:GetFullName()] = d
    end

    -- 1. test and dev instances
    local bad = {}
    for _, d in all do
        local nm = d.Name
        for _, f in M.FORBIDDEN_NAMES do
            if nm == f then
                table.insert(bad, d:GetFullName())
            end
        end
        if nm:match("_check$") then
            table.insert(bad, d:GetFullName())
        end
        for _, f in M.FORBIDDEN_FOLDERS do
            if nm == f and d.ClassName == "Folder" then
                table.insert(bad, d:GetFullName())
            end
        end
    end
    if #bad == 0 then
        pass("no Checks, GateRunner, GateData, RegressionIndex, TestLib, *_check, Dev or stories instance in the place")
    else
        fail("test or dev instances in the place: " .. table.concat(bad, ", "))
    end

    -- 2. the stripped modules
    local present = {}
    for _, full in M.STRIPPED_MODULES do
        if byFull[full] then
            table.insert(present, full)
        end
    end
    if #present == 0 then
        pass(#M.STRIPPED_MODULES .. " stripped modules absent (" .. table.concat(
            (function()
                local t = {}
                for _, f in M.STRIPPED_MODULES do
                    table.insert(t, lastName(f))
                end
                return t
            end)(),
            ", "
        ) .. ")")
    else
        fail("stripped modules present: " .. table.concat(present, ", "))
    end

    -- 3. MaterialVariants: each expected one exactly once, none elsewhere
    local seen, total, strays = {}, 0, {}
    for _, d in all do
        if d.ClassName == "MaterialVariant" then
            total += 1
            seen[d.Name] = (seen[d.Name] or 0) + 1
            if d.Parent == nil or d.Parent:GetFullName() ~= "MaterialService" then
                table.insert(strays, d:GetFullName())
            end
        end
    end
    local wrong = {}
    for _, nm in repo.materialVariants do
        if seen[nm] ~= 1 then
            table.insert(wrong, nm .. " x" .. tostring(seen[nm] or 0))
        end
    end
    if #wrong == 0 and #strays == 0 and total == #repo.materialVariants then
        pass(total .. " MaterialVariants, one copy of each, all directly under MaterialService")
    else
        fail(
            "MaterialVariants: expected "
                .. #repo.materialVariants
                .. " once each, found "
                .. total
                .. "; wrong: ["
                .. table.concat(wrong, ", ")
                .. "]; outside MaterialService: ["
                .. table.concat(strays, ", ")
                .. "]"
        )
    end

    -- 4. ReplicatedStorage.Assets holds every assets/roblox folder and no MaterialService
    local assets = byFull["ReplicatedStorage.Assets"]
    if not assets then
        fail("ReplicatedStorage.Assets is missing")
    else
        local missing = {}
        for _, f in repo.assetFolders do
            if not assets:FindFirstChild(f) then
                table.insert(missing, f)
            end
        end
        if #missing == 0 and not assets:FindFirstChild("MaterialService") then
            pass(#repo.assetFolders .. " assets/roblox folders under ReplicatedStorage.Assets, no MaterialService copy")
        else
            local msg = "ReplicatedStorage.Assets: missing [" .. table.concat(missing, ", ") .. "]"
            if assets:FindFirstChild("MaterialService") then
                msg ..= "; carries a MaterialService copy"
            end
            fail(msg)
        end
    end

    -- 5. the require scan
    local used = {}
    local unallowed, listed = {}, {}
    for _, d in all do
        if isScript(d) then
            local src = d.Source
            if src and src ~= "" then
                local hits, codeLines = M.scanSource(src)
                local full = d:GetFullName()
                for _, h in hits do
                    local row = nil
                    for idx, a in allow do
                        if a.instance == full and a.text == h.text then
                            row = idx
                            break
                        end
                    end
                    if not row then
                        table.insert(unallowed, full .. ":" .. h.line .. " [" .. h.name .. "] " .. h.text)
                    else
                        used[row] = true
                        local a = allow[row]
                        if a.underStudio and not M.underStudio(codeLines, h.line) then
                            table.insert(
                                unallowed,
                                full
                                    .. ":"
                                    .. h.line
                                    .. " is allow-listed as Studio-only but no longer sits under `if studio`: "
                                    .. h.text
                            )
                        else
                            table.insert(listed, full .. ":" .. h.line .. " - " .. h.text .. " (" .. a.reason .. ")")
                        end
                    end
                end
            end
        end
    end
    local stale = {}
    for idx, a in allow do
        if not used[idx] then
            table.insert(stale, a.instance .. " | " .. a.text)
        end
    end
    for _, l in listed do
        info("require-scan allow-listed hit: " .. l)
    end
    if #unallowed == 0 then
        pass("require scan: " .. #listed .. " allow-listed hit(s), no other line asks for a stripped name")
    else
        fail("require scan hits not on the allow list: " .. table.concat(unallowed, " || "))
    end
    if #stale == 0 then
        pass("require scan: every allow-list row matched a line")
    else
        fail("require scan: allow-list rows with no matching line: " .. table.concat(stale, " || "))
    end

    return { ok = ok, lines = lines }
end

return M
