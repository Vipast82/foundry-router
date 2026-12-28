--!nocheck
-- FreshRequire.spec.luau - the loader the story harness uses (tests/lib/FreshRequire.lua): an
-- edited component shows on the next mount, although `require` keeps the first value.
local luau = require("@lune/luau")

return function(T, L)
    local F = L.require("tests/lib/FreshRequire.lua")

    -- a small datamodel: { Name, Source, Parent, children by name }
    local function node(name, parent, source)
        local n = { Name = name, Parent = parent, Source = source }
        if parent ~= nil then
            parent[name] = n
        end
        return n
    end

    local function world()
        local shared = node("Shared", nil)
        local calls = { run = 0, original = 0, clear = 0 }
        local globals = {}
        local deps = {
            globals = globals,
            original = function(mod)
                calls.original += 1
                return { package = mod.Name }
            end,
            run = function(_, source)
                calls.run += 1
                return luau.load(source, {
                    debugName = "copy",
                    environment = { _G = globals, Shared = shared },
                    injectGlobals = true,
                })()
            end,
            clear = function()
                calls.clear += 1
            end,
        }
        return shared, F.new(deps), calls
    end

    T.test("an edited component shows on the next load, also two modules away", function()
        local shared, loader = world()
        node("Text", shared, "return 'A'")
        node("Component", shared, "return { text = require(script.Parent.Text) }")
        local story = node("Story", shared, "return require(Shared.Component)")
        T.eq(loader.require(story).text, "A")
        shared.Text.Source = "return 'B'"
        T.eq(loader.require(story).text, "B")
    end)

    T.test("nothing changed: every module runs once, and all share one value", function()
        local shared, loader, calls = world()
        node("State", shared, "return {}")
        node("One", shared, "return require(script.Parent.State)")
        node("Two", shared, "return require(Shared.State)")
        local story =
            node("Story", shared, "return { require(Shared.One), require(Shared.Two), pcall(require, Shared.State) }")
        local v = loader.require(story)
        T.ok(v[1] == v[2] and v[1] == v[4] and v[3] == true, "one State for all")
        T.eq(calls.run, 4)
        T.ok(loader.require(story) == v, "kept")
        T.eq(calls.run, 4)
    end)

    T.test("packages are never copied", function()
        local shared, loader, calls = world()
        local packages = node("Packages", shared)
        node("React", packages, "error('a copy of React')")
        local story = node("Story", shared, "return require(Shared.Packages.React)")
        T.eq(loader.require(story).package, "React")
        T.eq(calls.original, 1)
    end)

    T.test("an error names the module, and a ring of requires is one", function()
        local shared, loader = world()
        node("Bad", shared, "error('boom')")
        local story = node("Story", shared, "return require(Shared.Bad)")
        local ok, err = pcall(loader.require, story)
        T.ok(not ok and string.find(tostring(err), "Bad", 1, true) and string.find(tostring(err), "boom", 1, true))
        node("A", shared, "return require(Shared.B)")
        node("B", shared, "return require(Shared.A)")
        ok, err = pcall(loader.require, shared.A)
        T.ok(not ok and string.find(tostring(err), "recursively", 1, true), tostring(err))
        -- and the next load works
        shared.Bad.Source = "return 5"
        T.eq(loader.require(story), 5)
    end)

    T.test("a string require resolves from the module, not from its copy", function()
        local shared, loader = world()
        local function find(self, name)
            return rawget(self, name)
        end
        shared.FindFirstChild = find
        local ui = node("UI", shared, "")
        ui.FindFirstChild = find
        node("State", shared, "return 'state'")
        node("Theme", ui, "return 'theme'")
        local card = node("Card", ui, "return require(\"./Theme\") .. require(\"../State\") .. require(\"@self/Part\")")
        card.FindFirstChild = find
        node("Part", card, "return 'part'")
        T.eq(loader.require(card), "themestatepart")
        ui.Theme.Source = "return 'dark'"
        T.eq(loader.require(card), "darkstatepart")
        card.Source = "return require(\"./Gone\")"
        local ok, err = pcall(loader.require, card)
        T.ok(not ok and string.find(tostring(err), "./Gone", 1, true), tostring(err))
    end)

    T.test("the first line keeps its number", function()
        T.ok(not string.find(F.wrap("return 1", 3), "\n", 1, true))
        T.eq(F.wrap("return 1", 3), "local require, script = _G.__FreshRequire(3); return 1")
    end)
end
