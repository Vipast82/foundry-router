--!nocheck
-- Loader.luau — load Rojo-tree ModuleScripts from disk inside Lune, with just enough of the Roblox
-- environment for PURE modules (configs, utils, generators).
--
-- What it provides:
--   * `script`, `game:GetService(<service>)`, `game.<Service>` as virtual instances that map the
--     default.project.json tree onto src/ (ReplicatedStorage.Shared -> src/shared, ...).
--     Child lookup by name: <Name>.lua/.luau, <Name>.server.lua, <Name>.client.lua, <Name>/init.lua(u).
--     Methods: WaitForChild, FindFirstChild, GetChildren, IsA, GetFullName.
--   * `require(<virtual instance>)` (cached per file, like Roblox) and Loader.require("<path>").
--   * Roblox datatypes from @lune/roblox (Vector3, Color3, UDim2, CFrame, Enum, ...).
--   * `Random.new(seed)` — a DETERMINISTIC stand-in (Park–Miller, exact in doubles) with
--     NextInteger / NextNumber / Clone / Shuffle. Its sequence is NOT Roblox's: Lune specs must
--     assert properties (bounds, determinism, constraints), never numbers copied from Studio.
--   * `task`, `warn`, `tick`, `time`, `typeof`.
-- What it refuses (on purpose): Instance.new, workspace, Players, RunService events, DataStores,
-- remotes. A module that touches them at load time is not pure — test it in Studio instead.

local fs = require("@lune/fs")
local luau = require("@lune/luau")
local process = require("@lune/process")
local roblox = require("@lune/roblox")
local serde = require("@lune/serde")
local task = require("@lune/task")

local Loader = {}

local ROOT = process.cwd:gsub("\\", "/"):gsub("/$", "")
Loader.root = ROOT

local function notPure(what)
    return function()
        error(("%s is not available in Lune — this module is not pure; test it in Studio (Tier A/B)"):format(what), 2)
    end
end

-- ── deterministic Random stand-in ────────────────────────────────────────────────────────────
local M = 2147483647
local Random = {}
Random.__index = Random
function Random.new(seed)
    local s = math.floor(tonumber(seed) or os.time()) % M
    if s <= 0 then
        s = s + M - 1
    end
    return setmetatable({ _s = s }, Random)
end
function Random:_next()
    self._s = (self._s * 48271) % M
    return self._s / M
end
function Random:NextInteger(a, b)
    assert(type(a) == "number" and type(b) == "number" and a <= b, "NextInteger(min, max)")
    return a + math.floor(self:_next() * (b - a + 1)) % (b - a + 1)
end
function Random:NextNumber(a, b)
    local u = self:_next()
    if a == nil then
        return u
    end
    return a + u * (b - a)
end
function Random:Clone()
    return setmetatable({ _s = self._s }, Random)
end
function Random:Shuffle(t)
    for i = #t, 2, -1 do
        local j = self:NextInteger(1, i)
        t[i], t[j] = t[j], t[i]
    end
end
Loader.Random = Random

-- ── virtual instance tree from default.project.json ───────────────────────────────────────────
local Instance = {}
local cache = {} -- file path -> module result
local loading = {}

-- Lune's fs calls yield, and Luau cannot yield inside a metamethod (script.Parent.X runs in
-- __index), so every Rojo $path is indexed ONCE here and lookups never touch the disk.
local FILES, DIRS = {}, {}
local LISTING = {} -- dir -> its entry names, as scanned (what lookups saw; for the dependency record)
local function scan(rel)
    local full = ROOT .. "/" .. rel
    if fs.isFile(full) then
        FILES[rel] = true
    elseif fs.isDir(full) then
        DIRS[rel] = true
        local names = fs.readDir(full)
        LISTING[rel] = names
        for _, e in names do
            scan(rel .. "/" .. e)
        end
    end
end

-- ── dependency record (the per-spec results cache in tests/lune/run.luau) ─────────────────────
-- Every repo-relative input a spec reaches through this Loader is recorded, keyed by kind:
--   "f:<path>" = sha256 of the content it read ("-" = the file was missing)
--   "e:<path>" = the Loader.exists answer ("1" / "0")
--   "d:<dir>"  = the dir's entry list (sha256 of the sorted names, "-" = no such dir): Loader.list,
--                GetChildren, and every child lookup (script.Parent.X, init detection) in that dir
-- Module-cache hits record too, so a spec's list never depends on what ran before it. Lookups run
-- inside __index (no yielding there), so a dir is only marked there and hashed in depsTake().
local depRec = {} -- key -> hash ("?" = a dir still to hash)
local lastHash = {} -- path -> hash of its last read (module-cache hits reuse it)
local directIo = false -- a loaded .lua/.luau requires @lune/fs|process|net itself
local function hashText(s)
    return serde.hash("sha256", s)
end
local function noteFile(rel, content)
    local h = content and hashText(content) or "-"
    lastHash[rel] = h
    local key = "f:" .. rel
    if depRec[key] ~= nil and depRec[key] ~= h then
        h = "!changed-during-run" -- read twice with different content: never matches
    end
    depRec[key] = h
    if content and rel:match("%.luau?$") then
        for mod in content:gmatch("require%s*%(?%s*[\"']@lune/(%w+)[\"']") do
            if mod == "fs" or mod == "process" or mod == "net" then
                directIo = true
            end
        end
    end
end
local function noteDir(rel)
    if rel and depRec["d:" .. rel] == nil then
        depRec["d:" .. rel] = "?"
    end
end
-- "m:<tree key path>" = the $path of a tests/ mount a spec resolved (the runner's global key leaves
-- the tests/ mounts out, so a spec that uses one records it here)
local function noteMount(inst)
    if inst._mountKey then
        depRec["m:" .. inst._mountKey] = inst._path
    end
end
local function listingHash(names)
    local sorted = table.clone(names)
    table.sort(sorted)
    return hashText(table.concat(sorted, "\n"))
end
local function isFile(p)
    return FILES[p] == true
end
local function isDir(p)
    return DIRS[p] == true
end

local MODULE_EXT = { ".luau", ".lua" }
local SCRIPT_SUFFIX = { "", ".server", ".client" }

local function newInst(name, className, parent, path, isScriptFile, children)
    local self = {
        Name = name,
        ClassName = className,
        Parent = parent,
        _path = path,
        _file = isScriptFile,
        _kids = children or {},
    }
    return setmetatable(self, Instance)
end

local function resolveChild(inst, name)
    if inst._path and not inst._file then
        noteDir(inst._path)
    end
    local known = inst._kids[name]
    if known then
        noteMount(known)
        if known._path and not known._file then
            noteDir(known._path)
        end
        return known
    end
    if not inst._path or inst._file then
        return nil
    end
    local base = inst._path .. "/" .. name
    for _, suffix in SCRIPT_SUFFIX do
        for _, ext in MODULE_EXT do
            if isFile(base .. suffix .. ext) then
                local cls = suffix == ".server" and "Script"
                    or (suffix == ".client" and "LocalScript" or "ModuleScript")
                local c = newInst(name, cls, inst, base .. suffix .. ext, true)
                inst._kids[name] = c
                return c
            end
        end
    end
    if isDir(base) then
        noteDir(base)
        local initFile
        for _, ext in MODULE_EXT do
            if isFile(base .. "/init" .. ext) then
                initFile = base .. "/init" .. ext
            end
        end
        local c = newInst(name, initFile and "ModuleScript" or "Folder", inst, base, false)
        c._init = initFile
        inst._kids[name] = c
        return c
    end
    return nil
end

local methods = {}
function methods:FindFirstChild(name)
    return resolveChild(self, name)
end
function methods:WaitForChild(name)
    local c = resolveChild(self, name)
    if not c then
        error(
            ("WaitForChild: %s has no child %q (Lune never waits — the file is missing)"):format(
                self:GetFullName(),
                name
            ),
            2
        )
    end
    return c
end
function methods:GetChildren()
    local out = {}
    if self._path and not self._file then
        noteDir(self._path)
    end
    if self._path and not self._file and isDir(self._path) then
        local prefix = self._path .. "/"
        local entries = {}
        for p in FILES do
            if p:sub(1, #prefix) == prefix and not p:sub(#prefix + 1):find("/") then
                table.insert(entries, p:sub(#prefix + 1))
            end
        end
        for p in DIRS do
            if p:sub(1, #prefix) == prefix and not p:sub(#prefix + 1):find("/") then
                table.insert(entries, p:sub(#prefix + 1))
            end
        end
        table.sort(entries)
        for _, entry in entries do
            local nm = entry:gsub("%.server%.luau?$", ""):gsub("%.client%.luau?$", ""):gsub("%.luau?$", "")
            if nm ~= "init" and not nm:match("^%.") then
                local c = resolveChild(self, nm)
                if c then
                    table.insert(out, c)
                end
            end
        end
    end
    for _, c in self._kids do
        if not table.find(out, c) then
            table.insert(out, c)
        end
    end
    return out
end
function methods:IsA(cls)
    return self.ClassName == cls or cls == "Instance" or (cls == "LuaSourceContainer" and self._file)
end
function methods:GetFullName()
    local parts, n = {}, self
    while n and n.ClassName ~= "DataModel" do
        table.insert(parts, 1, n.Name)
        n = n.Parent
    end
    return table.concat(parts, ".")
end

Instance.__index = function(self, key)
    if type(key) == "string" and (key:sub(1, 1) == "_" or key == "Parent") then
        return nil -- private fields / the root's nil Parent: never a child lookup
    end
    if methods[key] then
        return methods[key]
    end
    local c = resolveChild(self, key)
    if c then
        return c
    end
    error(("%s is not a valid member of %s %q"):format(tostring(key), self.ClassName, self:GetFullName()), 2)
end
Instance.__tostring = function(self)
    return self.Name
end

-- A Rojo $path is a string, or { optional = "<path>" } for a folder that may be missing (Packages).
local function mountPath(node)
    local p = node["$path"]
    if type(p) == "table" then
        return p.optional
    end
    return p
end

local function buildTree(node, name, className, parent, keyPath)
    local inst = newInst(name, className or node["$className"] or "Folder", parent, mountPath(node), false)
    if mountPath(node) then
        local p = mountPath(node)
        if p:gsub("\\", "/"):sub(1, 6) == "tests/" then
            inst._mountKey = keyPath -- a tests/ mount: kept out of the runner's global key, recorded per spec
        end
        if isFile(p) then
            inst._file = true
            inst.ClassName = p:match("%.server%.luau?$") and "Script"
                or (p:match("%.client%.luau?$") and "LocalScript" or "ModuleScript")
        end
    end
    for k, v in node do
        if type(k) == "string" and k:sub(1, 1) ~= "$" and type(v) == "table" then
            local kp = keyPath == "" and k or (keyPath .. "/" .. k)
            inst._kids[k] = buildTree(v, k, v["$className"] or (parent == nil and k or nil), inst, kp)
        end
    end
    return inst
end

local project = serde.decode("json", fs.readFile(ROOT .. "/default.project.json"))
local function scanTree(node)
    if mountPath(node) then
        scan(mountPath(node))
    end
    for k, v in node do
        if type(k) == "string" and k:sub(1, 1) ~= "$" and type(v) == "table" then
            scanTree(v)
        end
    end
end
scanTree(project.tree)
local DataModel = buildTree(project.tree, "game", "DataModel", nil, "")
for name, svc in DataModel._kids do
    svc.ClassName = svc.ClassName == "Folder" and name or svc.ClassName
end
local game = DataModel
local gameMethods = {
    GetService = function(_, name)
        local s = DataModel._kids[name]
        if s then
            return s
        end
        error(
            ("game:GetService(%q) is not available in Lune — this module is not pure; test it in Studio"):format(name),
            2
        )
    end,
}
local dmMeta = getmetatable(DataModel)
setmetatable(DataModel, {
    __index = function(self, key)
        if gameMethods[key] then
            return gameMethods[key]
        end
        return dmMeta.__index(self, key)
    end,
    __tostring = function()
        return "game"
    end,
})
Loader.game = game

-- path -> instance (so a spec can say Loader.require("src/shared/Util/Rng.lua"))
local function instanceForPath(path)
    path = path:gsub("\\", "/")
    local function walk(inst)
        if inst._path and (path == inst._path or path:sub(1, #inst._path + 1) == inst._path .. "/") then
            noteMount(inst)
            local rest = path:sub(#inst._path + 2)
            local cur = inst
            if rest == "" then
                return cur
            end
            local segs = rest:split("/")
            for i, seg in segs do
                if i == #segs then
                    seg = seg:gsub("%.server%.luau?$", ""):gsub("%.client%.luau?$", ""):gsub("%.luau?$", "")
                end
                cur = resolveChild(cur, seg)
                if not cur then
                    return nil
                end
            end
            return cur
        end
        for _, k in inst._kids do
            local r = walk(k)
            if r then
                return r
            end
        end
        return nil
    end
    return walk(DataModel)
end

-- ── environment + require ────────────────────────────────────────────────────────────────────
local loadFile

local base = {
    game = game,
    workspace = setmetatable({}, { __index = notPure("workspace") }),
    Instance = setmetatable({ new = notPure("Instance.new") }, { __index = notPure("Instance") }),
    Random = Random,
    task = task,
    warn = function(...)
        print("[warn]", ...)
    end,
    tick = os.clock,
    time = os.clock,
    typeof = typeof,
}
for _, name in
    {
        "Vector3",
        "Vector2",
        "Color3",
        "UDim",
        "UDim2",
        "CFrame",
        "Enum",
        "NumberRange",
        "NumberSequence",
        "NumberSequenceKeypoint",
        "ColorSequence",
        "ColorSequenceKeypoint",
        "Rect",
        "BrickColor",
        "Font",
    }
do
    base[name] = (roblox :: any)[name]
end
-- The game's code sees Roblox's globals and what this file gives it, nothing of Lune: with these
-- three it could reach Lune's own require.
for _, name in { "getfenv", "setfenv", "loadstring" } do
    base[name] = notPure(name)
end
-- `debug.info(f, "f")` hands out functions, so only what a game uses is left; `_G` is the game's own
base.debug = {
    traceback = debug.traceback,
    info = function(at, ...)
        local what = (...)
        if type(at) == "thread" or (type(what) == "string" and string.find(what, "f", 1, true)) then
            error("Loader: debug.info of a thread or with \"f\" is not available", 2)
        end
        return debug.info(type(at) == "number" and at + 1 or at, what) -- + 1: this function is one level
    end,
    profilebegin = function() end,
    profileend = function() end,
}
base._G = {}
base.shared = base._G
Loader.env = base

local function requireInst(target)
    if type(target) == "table" and getmetatable(target) == Instance or target == DataModel then
        local file = target._file and target._path or target._init
        if not file then
            error(("require(%s): not a ModuleScript"):format(target:GetFullName()), 2)
        end
        return loadFile(file, target)
    end
    error("require() in Lune tests takes a virtual instance (script.Parent.X / game:GetService(...).Shared.X)", 2)
end

function loadFile(file, inst)
    if cache[file] ~= nil then
        if lastHash[file] and depRec["f:" .. file] == nil then
            depRec["f:" .. file] = lastHash[file]
        end
        return cache[file]
    end
    if loading[file] then
        error("cyclic require: " .. file, 2)
    end
    loading[file] = true
    local okRead, src = pcall(fs.readFile, ROOT .. "/" .. file)
    if not okRead then
        loading[file] = nil
        noteFile(file, nil)
        error(src, 0)
    end
    noteFile(file, src)
    -- luau.load replaces the environment's metatable when it injects the standard globals, so the
    -- Roblox shims are copied in as raw keys (a metatable __index would be silently dropped).
    local env = { script = inst or instanceForPath(file), require = requireInst }
    for k, v in base do
        env[k] = v
    end
    local fn = luau.load(src, { debugName = file, environment = env })
    local ok, result = pcall(fn)
    loading[file] = nil
    if not ok then
        error(("loading %s failed: %s"):format(file, tostring(result)), 0)
    end
    cache[file] = result
    return result
end

-- Load a module by repo-relative path. Files inside the Rojo tree get a real `script`; files outside
-- it (e.g. docs/design/map-v2-draft/examples/*.lua) get a bare script whose require() errors.
function Loader.require(path)
    local inst = instanceForPath(path)
    if not inst then
        inst = newInst(path:match("([^/]+)%.luau?$") or path, "ModuleScript", nil, path, true)
    end
    return loadFile(path, inst)
end

function Loader.reset()
    table.clear(cache)
end

function Loader.exists(path)
    local yes = fs.isFile(ROOT .. "/" .. path)
    depRec["e:" .. path] = yes and "1" or "0"
    return yes
end

function Loader.readFile(path)
    local ok, src = pcall(fs.readFile, ROOT .. "/" .. path)
    noteFile(path, ok and src or nil)
    if not ok then
        error(src, 0)
    end
    return src
end

function Loader.list(dir, pattern)
    local out = {}
    if not fs.isDir(ROOT .. "/" .. dir) then
        depRec["d:" .. dir] = "-"
        return out
    end
    local names = fs.readDir(ROOT .. "/" .. dir)
    depRec["d:" .. dir] = listingHash(names)
    for _, e in names do
        if not pattern or e:match(pattern) then
            table.insert(out, e)
        end
    end
    table.sort(out)
    return out
end

-- Start a fresh dependency record (the runner calls it before each spec file; L.reset() inside a
-- spec does NOT clear it).
function Loader.depsBegin()
    table.clear(depRec)
    directIo = false
end

-- The record since depsBegin(): { [key] = hash }, and whether a loaded file does its own I/O
-- (requires @lune/fs, @lune/process or @lune/net: its inputs are invisible here, so never reused).
function Loader.depsTake()
    local out = {}
    for key, h in depRec do
        if h == "?" then
            local d = key:sub(3)
            local names = LISTING[d]
            if not names and fs.isDir(ROOT .. "/" .. d) then
                names = fs.readDir(ROOT .. "/" .. d)
            end
            h = names and listingHash(names) or "-"
        end
        out[key] = h
    end
    return out, directIo
end

-- The CURRENT hash of one recorded key (the runner's reuse check).
function Loader.depHash(key)
    local kind, p = key:sub(1, 1), key:sub(3)
    local full = ROOT .. "/" .. p
    if kind == "f" then
        if not fs.isFile(full) then
            return "-"
        end
        local ok, src = pcall(fs.readFile, full)
        return ok and hashText(src) or "-"
    elseif kind == "e" then
        return fs.isFile(full) and "1" or "0"
    elseif kind == "d" then
        return fs.isDir(full) and listingHash(fs.readDir(full)) or "-"
    elseif kind == "m" then
        -- the CURRENT default.project.json's $path at that tree key path ("-" = no such mount)
        local okP, proj = pcall(function()
            return serde.decode("json", fs.readFile(ROOT .. "/default.project.json"))
        end)
        local node = okP and proj and proj.tree
        for _, seg in p:split("/") do
            node = type(node) == "table" and node[seg] or nil
        end
        local mp = type(node) == "table" and node["$path"]
        return type(mp) == "string" and mp or "-"
    end
    return "!unknown-kind"
end
Loader.hashText = hashText

return Loader
