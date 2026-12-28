--!nonstrict
--[[
FreshRequire.lua - load a module and everything it requires from the CURRENT source.

`require` keeps the value of a ModuleScript for as long as the VM lives, and the Edit VM lives as
long as Studio does. A story that was mounted, then mounted again after one of its components was
edited, showed the old component. This loader runs a copy of each module: the copy's `require`
is this loader and its `script` is the ORIGINAL ModuleScript, so relative and absolute paths,
children and pcall(require, x) all work as in the game. Values are kept until a source they were
made from changes; then every one of them is made again.

    local loader = FreshRequire.new()
    local value = loader.require(moduleScript)

Not copied, because they do not change between two mounts: ReplicatedStorage.Packages and
ServerPackages (React must be the same one everywhere), and a module whose source is too long to
write (LONG). Dev only: never required by game code.
--]]

local FreshRequire = {}

FreshRequire.LONG = 190000 -- ModuleScript.Source refuses to be set over 200,000 characters
FreshRequire.KEY = "__FreshRequire"

-- The copy's source: its own `require` and `script`, on the first line, so an error still
-- names the right line.
function FreshRequire.wrap(source, id)
    return ("local require, script = _G.%s(%d); "):format(FreshRequire.KEY, id) .. source
end

local function inPackages(mod)
    local node = mod
    while node ~= nil do
        if node.Name == "Packages" or node.Name == "ServerPackages" then
            return true
        end
        node = node.Parent
    end
    return false
end

-- The module a relative string names ("./Theme", "../Shared/State", "@self/Part") from `mod`; nil for
-- anything else (an alias), which a copy cannot find.
function FreshRequire.relative(mod, text)
    local parts = string.split(text, "/")
    local at
    if parts[1] == "@self" then
        at = mod
    elseif parts[1] == "." then
        at = mod.Parent
    elseif parts[1] == ".." then
        at = mod.Parent and mod.Parent.Parent
    else
        return nil
    end
    for i = 2, #parts do
        if at == nil then
            return nil
        end
        at = if parts[i] == ".." then at.Parent else at:FindFirstChild(parts[i])
    end
    return at
end

-- deps (Lune gives stand-ins): run(mod, source) -> value of a copy of `mod` with that source;
-- original(mod) -> plain require; clear() -> removes the copies; globals = _G
function FreshRequire.new(deps)
    deps = deps or FreshRequire.studio()
    local loader = {}
    local kept = {} -- [ModuleScript] = { source, value }
    local open = {} -- [ModuleScript] = true while it runs
    local byId, nextId = {}, 0

    local function changed()
        for mod, entry in kept do
            if mod.Source ~= entry.source then
                return true
            end
        end
        return false
    end

    function loader.load(mod, from)
        if
            type(mod) == "string"
            and from ~= nil
            and (string.sub(mod, 1, 1) == "." or string.sub(mod, 1, 5) == "@self")
        then
            local found = FreshRequire.relative(from, mod)
            if found == nil then
                error(string.format("%s: require(\"%s\") names no module from here", from.Name, mod), 2)
            end
            mod = found
        end
        if type(mod) ~= "userdata" and type(mod) ~= "table" then
            return deps.original(mod) -- an id: the engine's own error
        end
        if inPackages(mod) or #mod.Source > FreshRequire.LONG then
            return deps.original(mod)
        end
        local entry = kept[mod]
        if entry ~= nil then
            return entry.value
        end
        if open[mod] then
            error("Requested module was required recursively: " .. mod.Name, 2)
        end
        open[mod] = true
        nextId += 1
        byId[nextId] = mod
        local source = mod.Source
        local ok, value = pcall(deps.run, mod, FreshRequire.wrap(source, nextId))
        open[mod] = nil
        if not ok then
            error(mod.Name .. ": " .. tostring(value), 0)
        end
        kept[mod] = { source = source, value = value }
        return value
    end

    -- The one to call from outside: starts again when any source it used is not the same now.
    function loader.require(mod)
        if changed() then
            loader.reset()
        end
        deps.globals[FreshRequire.KEY] = function(id)
            local from = byId[id]
            return function(mod)
                return loader.load(mod, from)
            end, from
        end
        return loader.load(mod)
    end

    function loader.reset()
        table.clear(kept)
        table.clear(open)
        table.clear(byId)
        deps.clear()
    end

    return loader
end

function FreshRequire.studio()
    local folder = nil
    local function home()
        if folder == nil or folder.Parent == nil then
            folder = Instance.new("Folder")
            folder.Name = "__FreshRequire"
            folder.Archivable = false -- never saved with the place
            folder.Parent = game:GetService("ServerStorage")
        end
        return folder
    end
    return {
        -- selene: allow(global_usage)
        globals = _G,
        original = require,
        run = function(mod, source)
            local copy = Instance.new("ModuleScript")
            copy.Name = mod.Name
            copy.Archivable = false
            copy.Source = source
            copy.Parent = home()
            return require(copy)
        end,
        clear = function()
            if folder ~= nil then
                folder:Destroy()
                folder = nil
            end
        end,
    }
end

return FreshRequire
