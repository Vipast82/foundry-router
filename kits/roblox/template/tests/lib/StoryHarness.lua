--!nonstrict
--[[
StoryHarness.lua - mount one UI story into a dev-only capture ScreenGui in the
EDIT datamodel, dump its geometry, run the layout checker, unmount. Mounted at
ReplicatedStorage.TestLib.StoryHarness (tests/lib). Driven by the Foundry Studio gate
runner through the official Studio MCP execute_luau (datamodel Edit); never required
by game code.

    local H = require(ReplicatedStorage.TestLib.StoryHarness)
    local res = H.mountAndCheck("ReplicatedStorage.TestLib.SampleStory", fixture, {size = "1920x1080", story = "Sample.normal"})
    -- res: JSON-able table (HttpService:JSONEncode) - stays mounted for the capture
    H.unmount()

Story forms accepted (story = a ModuleScript, a dotted datamodel path to one, or a function):
  * builder function          function(target: Frame, fixture) -> cleanup?   (plain Kit / imperative UI)
  * UI Labs functional story  same as the builder (UI Labs passes `target`)
  * table with build          {build = function(target, fixture) -> cleanup?}
  * UI Labs React story       {story = function(props) -> element, react = React?, reactRoblox = ReactRoblox?}
                              mounted with ReactRoblox.createLegacyRoot (synchronous, deterministic);
                              React/ReactRoblox default to ReplicatedStorage.Packages.React/.ReactRoblox.
The fixture reaches the story as the second builder argument, or as props.fixture (+ props.controls
defaults) for React stories.

Mount details: StarterGui.__StoryHarness (ScreenInsets None, ResetOnSpawn false,
ZIndexBehavior Sibling) holding a full-screen transparent Frame "StoryRoot" the story mounts
into; the ScreenGui's AbsoluteSize is the simulated device size. A fresh clone of the story
ModuleScript is required on every mount, so edits synced by Rojo show up without a Studio
restart (a ModuleScript instance is the require cache key). Two Heartbeats (with a timed
fallback) let layout settle before anything is measured.
--]]

local RunService = game:GetService("RunService")
local StarterGui = game:GetService("StarterGui")
local ReplicatedStorage = game:GetService("ReplicatedStorage")

local StoryHarness = {}
StoryHarness.GUI_NAME = "__StoryHarness"
StoryHarness.MAX_GEOMETRY = 400

local current = nil -- {gui, root, cleanup, reactRoot, clone}

-- "ReplicatedStorage.TestLib.SampleStory" -> Instance (first segment is a service)
function StoryHarness.resolve(path)
    if typeof(path) == "Instance" then
        return path
    end
    local node = nil
    for part in string.gmatch(path, "[^%.]+") do
        if node == nil then
            local ok, svc = pcall(function()
                return game:GetService(part)
            end)
            node = ok and svc or game:FindFirstChild(part)
        else
            node = node:FindFirstChild(part)
        end
        if node == nil then
            error("StoryHarness: cannot resolve " .. tostring(path) .. " at " .. part)
        end
    end
    return node
end

local function settle()
    for _ = 1, 2 do
        local fired = false
        local conn = RunService.Heartbeat:Connect(function()
            fired = true
        end)
        local t0 = os.clock()
        while not fired and os.clock() - t0 < 0.5 do
            task.wait()
        end
        conn:Disconnect()
    end
end

local function loadStory(story)
    if type(story) == "function" or type(story) == "table" then
        return story, nil
    end
    local mod = StoryHarness.resolve(story)
    if not mod:IsA("ModuleScript") then
        error("StoryHarness: " .. mod:GetFullName() .. " is not a ModuleScript")
    end
    local clone = mod:Clone()
    clone.Name = mod.Name .. "__harness"
    clone.Parent = mod.Parent -- keeps script.Parent-relative requires working
    local ok, value = pcall(require, clone)
    if not ok then
        clone:Destroy()
        error("StoryHarness: require failed: " .. tostring(value))
    end
    return value, clone
end

local function findPackage(name)
    local pk = ReplicatedStorage:FindFirstChild("Packages")
    local m = pk and pk:FindFirstChild(name)
    return m and require(m) or nil
end

function StoryHarness.unmount()
    local c = current
    current = nil
    if c ~= nil then
        if c.reactRoot ~= nil then
            pcall(function()
                c.reactRoot:unmount()
            end)
        end
        if type(c.cleanup) == "function" then
            pcall(c.cleanup)
        end
        if c.clone ~= nil then
            c.clone:Destroy()
        end
    end
    local stale = StarterGui:FindFirstChild(StoryHarness.GUI_NAME)
    while stale ~= nil do
        stale:Destroy()
        stale = StarterGui:FindFirstChild(StoryHarness.GUI_NAME)
    end
end

-- Mounts and settles; returns {gui = ScreenGui, root = Frame}.
function StoryHarness.mount(story, fixture)
    StoryHarness.unmount()
    local gui = Instance.new("ScreenGui")
    gui.Name = StoryHarness.GUI_NAME
    gui.ScreenInsets = Enum.ScreenInsets.None
    gui.ResetOnSpawn = false
    gui.ZIndexBehavior = Enum.ZIndexBehavior.Sibling
    gui.DisplayOrder = 1000
    local root = Instance.new("Frame")
    root.Name = "StoryRoot"
    root.Size = UDim2.fromScale(1, 1)
    root.BackgroundTransparency = 1
    root.BorderSizePixel = 0
    root.Parent = gui
    gui.Parent = StarterGui
    local c = { gui = gui, root = root }
    current = c

    local value, clone = loadStory(story)
    c.clone = clone
    if type(value) == "function" then
        c.cleanup = value(root, fixture)
    elseif type(value) == "table" and type(value.build) == "function" then
        c.cleanup = value.build(root, fixture)
    elseif type(value) == "table" and type(value.story) == "function" then
        local React = value.react or findPackage("React")
        local ReactRoblox = value.reactRoblox or findPackage("ReactRoblox")
        if React == nil or ReactRoblox == nil then
            error("StoryHarness: React story but React/ReactRoblox not found (ReplicatedStorage.Packages)")
        end
        local props = { fixture = fixture, controls = {} }
        for k, v in pairs(value.controls or {}) do
            props.controls[k] = type(v) == "table" and v[1] or v
        end
        local reactRoot = ReactRoblox.createLegacyRoot(root)
        c.reactRoot = reactRoot
        reactRoot:render(value.story(props))
    else
        error("StoryHarness: unsupported story shape (" .. type(value) .. ")")
    end
    settle()
    return c
end

local function pathOf(inst, root)
    local parts = {}
    local node = inst
    while node ~= nil and node ~= root do
        table.insert(parts, 1, node.Name)
        node = node.Parent
    end
    return table.concat(parts, "/")
end

-- Plain-table geometry of every GuiObject under root (JSON-able), capped at MAX_GEOMETRY.
function StoryHarness.geometry(root, max)
    max = max or StoryHarness.MAX_GEOMETRY
    local out, total = {}, 0
    for _, d in ipairs(root:GetDescendants()) do
        if d:IsA("GuiObject") then
            total += 1
            if #out < max then
                local p, s = d.AbsolutePosition, d.AbsoluteSize
                table.insert(out, {
                    path = pathOf(d, root),
                    class = d.ClassName,
                    x = math.round(p.X),
                    y = math.round(p.Y),
                    w = math.round(s.X),
                    h = math.round(s.Y),
                    visible = d.Visible,
                    z = d.ZIndex,
                })
            end
        end
    end
    return out, total
end

-- Runs UiLayoutCheck on the mounted root; the work area is the ScreenGui's own rect
-- (ScreenInsets None) unless opts.workArea = {x,y,w,h} overrides it.
function StoryHarness.runChecks(panelName, opts)
    opts = opts or {}
    local c = current
    if c == nil then
        error("StoryHarness: nothing mounted")
    end
    local UiLayoutCheck = require(script.Parent:WaitForChild("UiLayoutCheck"))
    local ctx = UiLayoutCheck.captureContext()
    -- The ScreenGui's own absolute rect IS the simulated screen. In Edit mode it starts at
    -- y = -20 (Studio keeps a 20 px top inset: AbsolutePosition origin is below it, while a
    -- ScreenInsets None gui covers it), so never assume (0, 0).
    local s, p = c.gui.AbsoluteSize, c.gui.AbsolutePosition
    ctx.viewport = UiLayoutCheck.rect(p.X, p.Y, s.X, s.Y)
    local wa = opts.workArea
    ctx.workArea = wa and UiLayoutCheck.rect(wa.x, wa.y, wa.w, wa.h) or UiLayoutCheck.rect(p.X, p.Y, s.X, s.Y)
    local stats, lines = UiLayoutCheck.runChecks(panelName, c.root, ctx, { maxDetails = opts.maxDetails or 40 })
    return stats, lines, UiLayoutCheck
end

-- Mount + geometry + checks; leaves the story mounted for the capture. Never throws.
function StoryHarness.mountAndCheck(story, fixture, opts)
    opts = opts or {}
    local name = opts.story or tostring(story)
    local res = { ok = false, story = name, size = opts.size }
    local ok, err = pcall(function()
        local c = StoryHarness.mount(story, fixture)
        local s = c.gui.AbsoluteSize
        res.screen = { w = math.round(s.X), h = math.round(s.Y) }
        local geo, total = StoryHarness.geometry(c.root)
        res.geometry, res.nodes = geo, total
        local stats, lines, U = StoryHarness.runChecks(name, opts)
        res.lines = {}
        for _, l in ipairs(lines or {}) do
            table.insert(res.lines, l)
        end
        res.defects = U.defectCount(stats)
        res.summary = U.summaryLine(opts.size or (res.screen.w .. "x" .. res.screen.h), name, stats)
        res.ok = true
    end)
    if not ok then
        res.error = tostring(err)
    end
    return res
end

return StoryHarness
